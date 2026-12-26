"""The worker pool: order, bounds, errors, copies, and that nothing is left behind however a run ends.

The pool imports a task by the "module:function" of TASKS, so the tasks below are added to that table and the
children import this module. They wait for files, not for time, wherever an order of events matters.
"""

import enum
import fcntl
import importlib
import io
import itertools
import os
import pickle
import random
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import traceback
from collections import Counter
from collections.abc import Callable, Iterator
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import bettong
from bettong import worker
from bettong.errors import (
    BettongError,
    BlockedError,
    PolicyDeniedError,
    PreconditionError,
    ValidationError,
)


@pytest.mark.parametrize("bad", [0, 257, 10**200, True, 1.5])
def test_invalid_worker_counts_never_start_a_process(bad: Any) -> None:
    with pytest.raises(ValidationError) as invalid:
        worker.Workers(bad)
    assert invalid.value.code == "usage_invalid"
    with pytest.raises(BettongError) as internal:
        worker.Pool(bad)
    assert internal.value.code == "internal"


@pytest.mark.parametrize(("cpus", "expected"), [(1, 1), (3, 1), (7, 5), (258, 256), (1024, 256)])
def test_worker_defaults_are_bounded(monkeypatch: pytest.MonkeyPatch, cpus: int, expected: int) -> None:
    monkeypatch.setattr(os, "sched_getaffinity", lambda _pid: range(cpus), raising=False)
    assert worker.worker_count(None) == expected
    assert worker.worker_count(256) == 256
    assert worker.Pool(256).workers == 256


SECRET = "hunter2"
BIG = 50 << 20
BOTH = pytest.mark.parametrize("workers", [1, 4])
# Where the number of children cannot matter, two are quicker to start than four.
PAIR = pytest.mark.parametrize("workers", [1, 2])


def wait_for(condition: Callable[[], Any], seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the condition was not met in time"
        time.sleep(0.002)


def descriptors() -> int:
    return len(os.listdir("/dev/fd"))


def children(parent: int) -> set[int]:
    """The processes whose parent is parent, zombies included."""
    with subprocess.Popen(["ps", "-A", "-o", "pid=,ppid="], stdout=subprocess.PIPE, text=True) as ps:
        assert ps.stdout is not None
        rows = [line.split() for line in ps.stdout]
    return {int(pid) for pid, ppid in rows if int(ppid) == parent and int(pid) != ps.pid}


def has_children() -> bool:
    """Like children(os.getpid()), without starting ps."""
    try:
        os.waitpid(-1, os.WNOHANG)
    except ChildProcessError:
        return False
    return True


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def pids_in(folder: Path) -> list[str]:
    return [path.name for path in folder.iterdir() if path.name.isdigit()]


def announce(folder: str) -> None:
    Path(folder, str(os.getpid())).touch()


# A lab's classes: they must not cross, with or without children.


class Label(str):
    pass


class Colour(enum.Enum):
    RED = "red"


class Widget:
    pass


LAB_VALUES = {"str subclass": Label("x"), "enum": Colour.RED, "lab class": Widget()}


# The tasks. Each takes what setup returned and its job.


def _make(state: Any, kind: str) -> Any:
    return [LAB_VALUES[kind]]


def _origins(state: Any, names: list[str]) -> list[str]:
    return [importlib.import_module(name).__file__ or "" for name in names]


def _echo(state: Any, value: Any) -> Any:
    return value


def _state(state: Any, value: Any) -> Any:
    return state


def _mutate(state: Any, value: list[str]) -> list[str]:
    value.append("changed")
    return value


def _unsendable(state: Any, value: Any) -> Any:
    return lambda: value


def _delayed(state: Any, job: tuple[float, int]) -> int:
    time.sleep(job[0])
    return job[1]


def _step(state: Any, job: tuple[Any, list[str], str | None, BaseException | None]) -> Any:
    """Wait for the files, leave a mark, then raise or return."""
    value, files, mark, error = job
    wait_for(lambda: all(os.path.exists(name) for name in files))
    if mark:
        Path(mark).touch()
    if error is not None:
        raise error
    return value


def _meet(state: Any, job: tuple[str, int]) -> tuple[int, Any]:
    """Return only when that many processes are inside this task."""
    folder, count = job
    announce(folder)
    wait_for(lambda: len(pids_in(Path(folder))) >= count)
    return os.getpid(), state


def _note_setup(state: Any, log: str) -> int:
    with open(log, "a") as out:
        out.write(f"{os.getpid()}\n")
    return os.getpid()


def _hang(state: Any, folder: str) -> None:
    announce(folder)
    time.sleep(60)


def _second_hangs(state: Any, job: tuple[str, int, bool]) -> int:
    """Job 0 returns once job 1 is busy; job 1 never ends by itself and may ignore SIGTERM."""
    folder, number, ignores_sigterm = job
    if number:
        if ignores_sigterm:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
        _hang(state, folder)
    wait_for(lambda: pids_in(Path(folder)))
    return number


def _sized(state: Any, job: tuple[str, int]) -> bytes:
    announce(job[0])
    return b"x" * job[1]


def reply_pipes() -> list[int]:
    found = []
    for fd in range(3, 64):
        try:
            if stat.S_ISFIFO(os.fstat(fd).st_mode):
                if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY:
                    found.append(fd)
        except OSError:
            continue
    return found


def _die(state: Any, how: str) -> Any:
    if how == "killed":
        os.kill(os.getpid(), signal.SIGKILL)
    if how == "exits":
        os._exit(0)
    if how == "half a reply":
        for fd in reply_pipes():
            os.write(fd, (100).to_bytes(8) + b"half")
        os._exit(0)
    if how == "closes its pipe":
        for fd in reply_pipes():
            os.close(fd)
        time.sleep(60)
    return how


def _shout(state: Any, value: int) -> int:
    print("by-print", flush=True)
    assert sys.__stdout__ is not None
    sys.__stdout__.write("by-dunder\n")
    sys.__stdout__.flush()
    os.write(1, b"by-descriptor\n")
    subprocess.run([sys.executable, "-c", "print('by-grandchild')"], check=True)
    return value + os.read(0, 100).count(b"x")


def _interrupt_self(state: Any, value: int) -> int:
    os.kill(os.getpid(), signal.SIGINT)
    return value


TASKS = {
    name[1:]: f"test_worker:{name}"
    for name, task in list(globals().items())
    if name.startswith("_") and callable(task) and getattr(task, "__module__", "") == __name__
}


@pytest.fixture(autouse=True)
def guarded(capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A deadline for every test, and after it no child and no descriptor more than before."""
    for name, target in TASKS.items():
        monkeypatch.setitem(worker.TASKS, name, target)
    open_before = descriptors()
    previous = signal.signal(signal.SIGALRM, lambda *_: pytest.fail("the pool did not finish in time"))
    # repeats, because a close that the first alarm interrupts may wait again
    signal.setitimer(signal.ITIMER_REAL, 30, 5)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    if has_children():
        for pid in children(os.getpid()):
            os.kill(pid, signal.SIGKILL)
        pytest.fail("a child was left")
    assert descriptors() == open_before, "a descriptor was left open"


def results(workers: int, name: str, jobs: Any, setup: tuple[str, Any] | None = None) -> list[Any]:
    with worker.Pool(workers, setup) as pool:
        return list(pool.run(name, jobs))


def failure(workers: int, name: str, jobs: Any, setup: tuple[str, Any] | None = None) -> BettongError:
    with pytest.raises(BettongError) as caught:
        results(workers, name, jobs, setup)
    return caught.value


# Results and bounds


@pytest.mark.parametrize("workers", [1, 2, 4])
def test_results_come_in_the_order_of_the_jobs(workers: int) -> None:
    rng = random.Random(7)
    jobs = [(rng.choice([0, 0, 0.001, 0.02]), number) for number in range(60)]
    assert results(workers, "delayed", jobs) == list(range(60))


def test_a_first_job_that_ends_last_still_comes_first(tmp_path: Path) -> None:
    last = str(tmp_path / "last")
    jobs = [(0, [last], None, None), (1, [], None, None), (2, [], None, None), (3, [], last, None)]
    assert results(4, "step", jobs) == [0, 1, 2, 3]


@pytest.mark.parametrize("workers", [1, 2, 4])
def test_at_most_twice_the_workers_is_taken_ahead(workers: int, tmp_path: Path) -> None:
    # The first job waits until the rest of the window has run, so a longer window would show.
    marks = [str(tmp_path / str(n)) for n in range(2 * workers)]
    given: list[Any] = []
    ahead: list[int] = []

    def jobs() -> Iterator[Any]:
        for n in itertools.count():
            ahead.append(n + 1 - len(given))
            if workers > 1 and n == 0:
                yield (n, marks[1:], None, None)
            else:
                yield (n, [], marks[n] if n < len(marks) else None, None)

    with worker.Pool(workers) as pool:
        for value in pool.run("step", jobs()):
            given.append(value)
            if len(given) == 40:
                break
    assert given == list(range(40))
    assert max(ahead) <= 2 * workers


@BOTH
def test_an_empty_job_list(workers: int) -> None:
    assert results(workers, "echo", []) == []


def test_runs_follow_each_other_in_one_pool() -> None:
    with worker.Pool(2) as pool:
        assert list(pool.run("echo", range(5))) == list(range(5))
        assert list(pool.run("canonical_json", [{"b": 1, "a": 2}])) == [b'{"a":2,"b":1}']


@BOTH
def test_bettongs_own_tasks(workers: int) -> None:
    from test_rules import base

    document = base()
    assert results(workers, "compile_rules", [document]) == [worker.compile_rules(**document)]
    assert results(workers, "canonical_json", [[2, 1]], ("compile_rules", document)) == [b"[2,1]"]


# Copies


@BOTH
def test_tasks_work_on_copies(workers: int) -> None:
    mine = ["kept"]
    assert results(workers, "mutate", [mine, mine]) == [["kept", "changed"]] * 2
    assert mine == ["kept"]
    (back,) = results(workers, "echo", [mine])
    assert back == mine and back is not mine


@BOTH
def test_a_job_is_encoded_when_it_is_taken(workers: int) -> None:
    def reused() -> Iterator[list[int]]:
        buffer = [0]
        for number in range(30):
            buffer[0] = number
            yield buffer

    assert results(workers, "echo", reused()) == [[number] for number in range(30)]


def test_a_result_is_a_copy_of_what_the_worker_holds() -> None:
    with worker.Pool(1, ("echo", ["kept"])) as pool:
        for value in pool.run("state", range(3)):
            assert value == ["kept"]
            value.append("changed by the caller")


@PAIR
@pytest.mark.parametrize(("name", "job"), [("echo", threading.Lock()), ("unsendable", 1)])
def test_what_cannot_be_sent_is_refused_in_both_modes(workers: int, name: str, job: Any) -> None:
    assert failure(workers, name, [job]).code == "internal"


@pytest.mark.parametrize("kind", LAB_VALUES)
def test_a_labs_class_is_refused_alike_as_job_and_as_result(kind: str) -> None:
    for name, jobs in (("echo", ["ok", {"nested": [LAB_VALUES[kind]]}, "ok"]), ("make", [kind, kind])):
        seen = []
        for workers in (1, 4):
            given: list[Any] = []
            with worker.Pool(workers) as pool, pytest.raises(BettongError) as caught:
                for value in pool.run(name, jobs):
                    given.append(value)
            assert given == jobs[: 1 if name == "echo" else 0]
            seen.append(caught.value.to_dict())
        assert seen[0] == seen[1] and seen[0]["code"] == "internal"


class Calls:
    """Pickles as a call of function."""

    def __init__(self, function: Callable[..., Any], *arguments: Any) -> None:
        self.function, self.arguments = function, arguments

    def __reduce__(self) -> tuple[Callable[..., Any], tuple[Any, ...]]:
        return self.function, self.arguments


@BOTH
@pytest.mark.parametrize("named", ["eval", "getattr", "os.system", "io.FileIO"])
def test_a_job_that_names_a_function_is_refused(
    workers: int, named: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mark = tmp_path / "ran"
    ran: list[str] = []
    if named == "eval":
        job = Calls(eval, f"open({str(mark)!r}, 'w')")
    elif named == "getattr":
        job = Calls(getattr, "text", "upper")
    elif named == "io.FileIO":
        # The same trick for a class, which only the dot gives away.
        class StandInClass:
            def __init__(self, *arguments: str) -> None:
                ran.append(arguments[0])

        StandInClass.__module__, StandInClass.__qualname__ = "bettong.worker", "io.FileIO"
        monkeypatch.setattr(io, "FileIO", StandInClass)
        job = Calls(StandInClass, str(mark), "w")
    else:
        # A stand-in here makes the pickle say bettong.worker, os.system; in a child that is the real one.
        def stand_in(command: str) -> None:
            ran.append(command)

        stand_in.__module__, stand_in.__qualname__ = "bettong.worker", "os.system"
        monkeypatch.setattr(os, "system", stand_in)
        job = Calls(stand_in, f"touch {shlex.quote(str(mark))}")
    assert named.encode() in pickle.dumps(job, pickle.HIGHEST_PROTOCOL)
    assert failure(workers, "echo", [job]).code == "internal"
    assert not mark.exists() and not ran


@BOTH
def test_a_labs_class_as_the_setup_argument_is_refused(workers: int) -> None:
    assert failure(workers, "state", [1], ("echo", Widget())).code == "internal"


@BOTH
def test_plain_data_passes(workers: int) -> None:
    values = [None, True, 1.5, 2**80, "text", b"b", bytearray(b"c"), (1, [2]), {"k": {3}}, frozenset({4})]
    values += [Fraction(1, 3), Counter({"kg": 2})]
    back = results(workers, "echo", values)
    assert back == values and [type(value) for value in back] == [type(value) for value in values]


# Errors


def plain(value: Any) -> tuple[Any, list[str], None, None]:
    return (value, [], None, None)


def raising(error: BaseException) -> tuple[None, list[str], None, BaseException]:
    return (None, [], None, error)


@PAIR
@pytest.mark.parametrize(
    "kind", [BettongError, ValidationError, BlockedError, PolicyDeniedError, PreconditionError]
)
def test_a_bettong_error_keeps_class_and_fields(workers: int, kind: type[BettongError]) -> None:
    retryable = kind in (BettongError, BlockedError, PreconditionError)
    sent = kind("the widget", code="widget_bad", next_action="Mend it.", retryable=retryable)
    error = failure(workers, "step", [raising(sent)])
    assert type(error) is kind and error is not sent
    assert error.to_dict() == sent.to_dict()
    assert str(error) == "the widget"


@PAIR
@pytest.mark.parametrize("kind", [RuntimeError, KeyError, SystemExit])
def test_another_exception_shows_its_type_only(
    workers: int, kind: type[BaseException], capfd: pytest.CaptureFixture[str]
) -> None:
    error = failure(workers, "step", [raising(kind(SECRET))])
    assert type(error) is BettongError and error.code == "internal"
    assert kind.__name__ in error.message
    shown = "".join(traceback.format_exception(error)) + repr(error.to_dict())
    assert SECRET not in shown + "".join(capfd.readouterr())


@BOTH
def test_the_first_failing_job_wins_over_a_later_one_that_failed_before(workers: int, tmp_path: Path) -> None:
    # With workers: job 1 waits for job 3, which the worker of job 2 takes only after job 2 has answered.
    later = str(tmp_path / "later")
    first = ValidationError("first", code="first_bad")
    second = BlockedError("second", code="second_bad")
    jobs = [
        plain(0),
        (1, [later] if workers > 1 else [], None, first),
        raising(second),
        (3, [], later, None),
    ]
    given: list[Any] = []
    with worker.Pool(2 if workers > 1 else 1) as pool:
        with pytest.raises(ValidationError) as caught:
            for value in pool.run("step", jobs):
                given.append(value)
    assert (caught.value.code, given) == ("first_bad", [0])


def test_an_error_does_not_wait_for_later_jobs(tmp_path: Path) -> None:
    mark = str(tmp_path / "later")
    jobs = [(0, [mark], None, ValidationError("first", code="first_bad")), (1, [], mark, None)]
    jobs += [(2, [str(tmp_path / "never")], None, None)]
    assert failure(2, "step", jobs).code == "first_bad"


@PAIR
@pytest.mark.parametrize("name", ["nope", "", "bettong.worker:_canonical_json", "_canonical_json"])
def test_a_name_outside_the_table_is_refused(workers: int, name: str) -> None:
    assert failure(workers, name, [1]).code == "internal"
    assert failure(workers, "echo", [1], (name, 1)).code == "internal"


@BOTH
@pytest.mark.parametrize("kind", [RuntimeError, KeyboardInterrupt])
def test_a_job_iterator_that_raises(workers: int, kind: type[BaseException]) -> None:
    def jobs() -> Iterator[int]:
        yield from range(3)
        raise kind("from the iterator")

    given: list[int] = []
    with worker.Pool(workers) as pool:
        with pytest.raises(kind):
            for value in pool.run("echo", jobs()):
                given.append(value)
    assert given == list(range(len(given)))


# Setup


def test_setup_runs_once_in_each_child(tmp_path: Path) -> None:
    log = tmp_path / "log"
    with worker.Pool(4, ("note_setup", str(log))) as pool:
        seen: list[tuple[int, int]] = []
        for round_ in ("one", "two"):
            folder = tmp_path / round_
            folder.mkdir()
            seen += pool.run("meet", [(str(folder), 4)] * 4)
    ran = [int(line) for line in log.read_text().split()]
    assert len(ran) == len(set(ran)) == 4 and os.getpid() not in ran
    assert {pid for pid, _ in seen} == set(ran)
    assert all(pid == state for pid, state in seen), "a task got the state of another process"


def test_setup_runs_once_without_children(tmp_path: Path) -> None:
    log = tmp_path / "log"
    with worker.Pool(1, ("note_setup", str(log))) as pool:
        assert list(pool.run("state", range(5))) == [os.getpid()] * 5
        assert list(pool.run("state", range(2))) == [os.getpid()] * 2
    assert log.read_text().split() == [str(os.getpid())]


@BOTH
def test_a_setup_that_fails(workers: int) -> None:
    sent = PreconditionError("no widgets", code="widgets_missing", next_action="Add one.")
    error = failure(workers, "echo", range(20), ("step", raising(sent)))
    assert type(error) is PreconditionError and error.to_dict() == sent.to_dict()
    other = failure(workers, "echo", range(20), ("step", raising(RuntimeError(SECRET))))
    assert other.code == "internal" and SECRET not in other.message


# Workers that end


def assert_worker_failed(error: BettongError) -> None:
    assert type(error) is BlockedError
    assert (error.code, error.retryable) == ("worker_failed", True)


@pytest.mark.parametrize("how", ["killed", "exits", "half a reply", "closes its pipe"])
def test_a_child_that_ends_or_closes_its_pipe(how: str) -> None:
    assert_worker_failed(failure(2, "die", ["stays", how, "stays", "stays", "stays", "stays"]))


@pytest.mark.parametrize("how", ["killed", "exits"])
def test_a_child_that_ends_before_it_reads_a_large_job(how: str) -> None:
    assert_worker_failed(failure(2, "echo", [bytes(8 << 20)] * 3, ("die", how)))


def test_a_child_that_cannot_be_started(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    started = []
    popen = subprocess.Popen

    def third_fails(command: Any, *args: Any, **kwargs: Any) -> Any:
        if command[0] == sys.executable:
            started.append(command)
            if len(started) == 3:
                raise OSError("no more processes")
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", third_fails)
    assert_worker_failed(failure(4, "echo", [1]))


@pytest.mark.parametrize("large", [0, 1])
def test_a_pipe_that_breaks_when_it_is_watched(large: int, monkeypatch: pytest.MonkeyPatch) -> None:
    # A job too large for the pipe is watched for writing; on macOS that can raise if the child just ended.
    register = selectors.DefaultSelector.register
    broken: list[Any] = []

    def once(self: Any, fileobj: Any, events: int, data: Any = None) -> Any:
        if events & selectors.EVENT_WRITE and not broken:
            broken.append(fileobj)
            raise BrokenPipeError
        return register(self, fileobj, events, data)

    monkeypatch.setattr(selectors.DefaultSelector, "register", once)
    jobs = [b"first", b"last"]
    jobs.insert(large, bytes(8 << 20))
    given: list[bytes] = []
    with worker.Pool(2) as pool:
        with pytest.raises(BettongError) as caught:
            for value in pool.run("echo", jobs):
                given.append(value)
    assert broken
    assert_worker_failed(caught.value)
    assert given == jobs[:large]


@BOTH
def test_a_pool_is_entered_once(workers: int) -> None:
    with worker.Pool(workers) as pool:
        with pytest.raises(BettongError) as while_open:
            pool.__enter__()
    with pytest.raises(BettongError) as after_close:
        pool.__enter__()
    assert (while_open.value.code, after_close.value.code) == ("internal", "internal")


PYTHON = f'exec {shlex.quote(sys.executable)} "$@"'


@pytest.mark.parametrize(
    ("script", "retryable"),
    [
        (f"echo a warning from start-up\n{PYTHON}", False),
        # read as a length, these would be an empty frame
        (f"printf '\\0\\0\\0\\0\\0\\0\\0\\0'\n{PYTHON}", False),
        ("exit 3", True),
    ],
    ids=["prints a line", "prints zeros", "ends"],
)
def test_a_child_that_does_not_greet(
    script: str, retryable: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    executable = tmp_path / "python"
    executable.write_text(f"#!/bin/sh\n{script}\n")
    executable.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(executable))
    started = time.monotonic()
    error = failure(2, "echo", [1])
    assert time.monotonic() - started < 15
    assert type(error) is BlockedError
    assert (error.code, error.retryable) == ("worker_failed", retryable)


def test_a_child_with_another_bettong_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bettong, "__version__", "0.0.0-not-installed")
    error = failure(2, "echo", [1])
    assert type(error) is BlockedError
    assert (error.code, error.retryable) == ("worker_failed", False)


def test_what_a_child_prints_goes_to_standard_error(capfd: pytest.CaptureFixture[str]) -> None:
    assert results(2, "shout", range(3)) == [0, 1, 2]
    out, err = capfd.readouterr()
    assert out == ""
    for word in ("by-print", "by-dunder", "by-descriptor", "by-grandchild"):
        assert err.count(word) == 3


def test_a_child_ignores_sigint() -> None:
    assert results(2, "interrupt_self", range(4)) == [0, 1, 2, 3]


# Large jobs and results


@pytest.mark.parametrize("workers", [1, 2])
def test_fifty_megabytes_both_ways(workers: int) -> None:
    jobs = [bytes([number]) * BIG for number in (1, 2)] + [b"small"]
    assert results(workers, "echo", jobs) == jobs


# Ending early


@pytest.mark.parametrize("how", ["close", "break", "error in the loop", "KeyboardInterrupt"])
def test_ending_early_leaves_nothing(how: str, tmp_path: Path) -> None:
    jobs = [(str(tmp_path), number, how == "close") for number in (0, 1)]
    error = {"error in the loop": RuntimeError, "KeyboardInterrupt": KeyboardInterrupt}.get(how)
    try:
        with worker.Pool(2) as pool:
            run = pool.run("second_hangs", jobs)
            for value in run:
                assert value == 0 and children(os.getpid())
                if error:
                    raise error
                break
            if how == "close":
                run.close()  # the pool stays, for the next run; leaving the context stops the hanging job
    except (RuntimeError, KeyboardInterrupt) as caught:
        assert type(caught) is error
    else:
        assert error is None
    assert not [pid for pid in pids_in(tmp_path) if alive(int(pid))]


def test_a_run_left_early_keeps_the_workers_for_the_next() -> None:
    with worker.Pool(2) as pool:
        run = pool.run("echo", range(20))
        assert next(run) == 0
        before = children(os.getpid())
        run.close()
        assert children(os.getpid()) == before
        assert list(pool.run("echo", range(100, 120))) == list(range(100, 120))
        assert children(os.getpid()) == before


def test_a_run_left_half_done_in_this_process_holds_nothing_open() -> None:
    before = descriptors()
    left = worker.Workers(1).run("echo", range(3), packs=3)
    assert next(left) == 0
    assert descriptors() == before


@BOTH
def test_a_pool_that_is_never_entered_opens_nothing(workers: int) -> None:
    before = descriptors()
    pool = worker.Pool(workers)
    assert descriptors() == before
    pool.close()


def test_two_pools_at_once(tmp_path: Path) -> None:
    with worker.Pool(2, ("echo", "left")) as left, worker.Pool(2, ("echo", "right")) as right:
        a, b = left.run("state", range(20)), right.run("state", range(20))
        assert [next(a), next(b), next(a), next(b)] == ["left", "right"] * 2
        with pytest.raises(BettongError):
            list(worker.Pool(1).run("echo", [1]))  # not entered
        a.close()
        assert list(b) == ["right"] * 18
        assert list(left.run("state", range(3))) == ["left"] * 3, "closing one run touched its pool"
        assert len(children(os.getpid())) == 4
    with worker.Pool(2) as outer:
        assert_worker_failed(failure(2, "die", ["killed"]))
        assert list(outer.run("echo", range(5))) == list(range(5))


# Another parent: its own script, signals, a kill

PRELUDE = """
import os, signal, sys, time
from pathlib import Path
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
import test_worker as t
from bettong import worker
worker.TASKS.update(t.TASKS)
folder = Path(sys.argv[2])
signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})
signal.signal(signal.SIGINT, signal.default_int_handler)
"""
INTERRUPTED = """
before = t.descriptors()
try:
    with worker.Pool(3) as pool:
        list(pool.run("hang", [str(folder)] * 6))
except KeyboardInterrupt:
    print(t.descriptors() - before, len(t.children(os.getpid())))
"""


@pytest.fixture
def parent(tmp_path: Path) -> Iterator[Callable[[str], subprocess.Popen[str]]]:
    """Start a parent process in a group of its own; whatever is left of the group is killed afterwards."""
    started: list[subprocess.Popen[str]] = []

    def start(body: str, *arguments: str) -> subprocess.Popen[str]:
        command = [
            sys.executable,
            "-c",
            PRELUDE + body,
            str(Path(__file__).parent),
            str(tmp_path),
            *arguments,
        ]
        process = subprocess.Popen(
            command,
            cwd=tmp_path,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        started.append(process)
        return process

    yield start
    for process in started:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        process.communicate()


@pytest.mark.parametrize(("target", "when"), [("group", "busy"), ("parent", "busy"), ("group", "starting")])
def test_sigint(parent: Callable[..., subprocess.Popen[str]], tmp_path: Path, target: str, when: str) -> None:
    process = parent(INTERRUPTED)
    if when == "busy":
        wait_for(lambda: len(pids_in(tmp_path)) == 3)
    else:
        wait_for(lambda: children(process.pid))
    workers = children(process.pid)
    (os.killpg if target == "group" else os.kill)(process.pid, signal.SIGINT)
    out, err = process.communicate(timeout=20)
    assert (process.returncode, out.split()) == (0, ["0", "0"]), err
    assert "Traceback" not in err
    wait_for(lambda: not any(alive(pid) for pid in workers))


KILLED = {
    "in setup": """
with worker.Pool(3, ("hang", str(folder))) as pool:
    list(pool.run("echo", range(3)))
""",
    "busy": """
with worker.Pool(3) as pool:
    list(pool.run("hang", [str(folder)] * 3))
""",
    "idle": """
with worker.Pool(3) as pool:
    list(pool.run("meet", [(str(folder), 3)] * 3))
    (folder / "ready").touch()
    time.sleep(60)
""",
    "writing a reply": """
with worker.Pool(3) as pool:
    run = pool.run("sized", [(str(folder), size) for size in (1, 20 << 20, 20 << 20)])
    next(run)
    t.wait_for(lambda: len(t.pids_in(folder)) == 3)
    (folder / "ready").touch()
    time.sleep(60)
""",
}


@pytest.mark.parametrize("state", KILLED)
def test_a_killed_parent_leaves_no_child(
    parent: Callable[..., subprocess.Popen[str]], tmp_path: Path, state: str
) -> None:
    process = parent(KILLED[state])
    if state in ("in setup", "busy"):
        wait_for(lambda: len(pids_in(tmp_path)) == 3)
    else:
        wait_for((tmp_path / "ready").exists)
    workers = children(process.pid)
    assert len(workers) == 3
    try:
        process.kill()
        process.wait()
        wait_for(lambda: not any(alive(pid) for pid in workers), 10)
    finally:
        for pid in filter(alive, workers):
            os.kill(pid, signal.SIGKILL)


SHADOWED = """
import json, queue, fractions
bad = folder / "bad"
(bad / "bettong").mkdir(parents=True)
for name in ("queue.py", "fractions.py", "sitecustomize.py", "bettong/__init__.py", "bettong/worker.py"):
    mark = repr(str(folder / ("loaded-" + name.replace("/", "-"))))
    (bad / name).write_text(f"open({mark}, 'w').close()\\nraise ImportError('the wrong file')\\n")
sys.path.insert(0, str(bad))
os.environ["PYTHONPATH"] = str(bad)
os.chdir(bad)
names = ["bettong", "bettong.worker", "bettong.rules", "queue", "fractions"]
with worker.Pool(2) as pool:
    for where in pool.run("origins", [names] * 4):
        print(where == [sys.modules[name].__file__ for name in names])
    print(list(pool.run("echo", [fractions.Fraction(1, 3)])) == [fractions.Fraction(1, 3)])
"""


def test_a_folder_put_first_on_the_path_does_not_reach_the_children(
    parent: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    process = parent(SHADOWED)
    out, err = process.communicate(timeout=20)
    assert (process.returncode, out.split()) == (0, ["True"] * 5), err
    assert not list(tmp_path.glob("loaded-*"))


# A signal the parent sends itself at a chosen moment, with a second thread, which a signal mask of the first
# one does not cover. The wakeup pipe shows that the signal arrived before the pool goes on.
SELF_SIGNAL = """
import select, subprocess, threading
reading, writing = os.pipe()
os.set_blocking(writing, False)
signal.set_wakeup_fd(writing)
threading.Thread(target=time.sleep, args=(60,), daemon=True).start()
method, call, number = sys.argv[3], int(sys.argv[4]), getattr(signal, sys.argv[5])

class Alarm(Exception):
    pass

def alarm(number, frame):
    raise Alarm

signal.signal(signal.SIGALRM, alarm)
real, calls = getattr(subprocess.Popen, method), []

def interrupting(self, *args, **kwargs):
    result = real(self, *args, **kwargs)
    calls.append(1)
    if len(calls) == call:
        os.kill(os.getpid(), number)
        assert select.select([reading], [], [], 10)[0]
    return result

setattr(subprocess.Popen, method, interrupting)
before, caught = t.descriptors(), "nothing"
try:
    with worker.Pool(3) as pool:
        list(pool.run("echo", range(6)))
except (KeyboardInterrupt, Alarm) as error:
    caught = type(error).__name__
setattr(subprocess.Popen, method, real)
print(
    caught,
    t.descriptors() - before,
    len(t.children(os.getpid())),
    signal.SIGINT in signal.pthread_sigmask(signal.SIG_BLOCK, []),
    signal.getsignal(signal.SIGINT) is signal.default_int_handler,
)
"""


@pytest.mark.parametrize(
    ("method", "call", "number", "raised"),
    [
        ("__init__", 2, "SIGINT", "KeyboardInterrupt"),
        ("terminate", 1, "SIGINT", "KeyboardInterrupt"),
        ("terminate", 1, "SIGALRM", "Alarm"),
        ("wait", 2, "SIGALRM", "Alarm"),
    ],
    ids=["SIGINT while starting", "SIGINT while closing", "SIGALRM at terminate", "SIGALRM at wait"],
)
def test_a_signal_while_the_pool_starts_or_closes(
    parent: Callable[..., subprocess.Popen[str]], method: str, call: int, number: str, raised: str
) -> None:
    process = parent(SELF_SIGNAL, method, str(call), number)
    out, err = process.communicate(timeout=20)
    assert (process.returncode, out.split()) == (0, [raised, "0", "0", "False", "True"]), err


FORKED = """
with worker.Pool(3) as pool:
    list(pool.run("meet", [(str(folder), 3)] * 3))
    if os.fork() == 0:
        (folder / "forked").write_text(str(os.getpid()))
        time.sleep(60)
        os._exit(0)
    time.sleep(60)
"""


def test_workers_end_once_a_killed_parents_fork_has_ended(
    parent: Callable[..., subprocess.Popen[str]], tmp_path: Path
) -> None:
    process = parent(FORKED)
    mark = tmp_path / "forked"
    wait_for(lambda: mark.exists() and mark.read_text())
    forked = int(mark.read_text())
    workers = children(process.pid) - {forked}
    assert len(workers) == 3
    try:
        process.kill()
        process.wait()
        # The fork holds the pipes, so the workers may live as long as it does, and no longer.
        os.kill(forked, signal.SIGKILL)
        wait_for(lambda: not any(alive(pid) for pid in workers), 10)
    finally:
        for pid in filter(alive, [*workers, forked]):
            os.kill(pid, signal.SIGKILL)


def test_a_script_without_a_main_guard_is_not_run_again(tmp_path: Path) -> None:
    script = tmp_path / "lab.py"
    script.write_text(
        "from bettong import worker\n"
        "open('ran', 'a').write('once\\n')\n"
        "with worker.Pool(2) as pool:\n"
        "    print(list(pool.run('canonical_json', [1, 2, 3])))\n"
    )
    done = subprocess.run(
        [sys.executable, str(script)], cwd=tmp_path, capture_output=True, text=True, timeout=20
    )
    assert (done.returncode, done.stdout) == (0, "[b'1', b'2', b'3']\n"), done.stderr
    assert (tmp_path / "ran").read_text() == "once\n"


def test_a_child_imports_bettong_from_where_the_parent_did(tmp_path: Path) -> None:
    copy = tmp_path / "copy"
    shutil.copytree(Path(worker.__file__).parent, copy / "bettong")
    (copy / "probe.py").write_text(
        "import os, bettong\ndef where(state, job):\n    return os.getpid(), bettong.__file__\n"
    )
    script = (
        "import os, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from bettong import worker\n"
        "worker.TASKS['where'] = 'probe:where'\n"
        "with worker.Pool(2) as pool:\n"
        "    ((pid, where),) = pool.run('where', [0])\n"
        "print(pid != os.getpid(), where)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script, str(copy)], capture_output=True, text=True, timeout=20
    )
    assert done.stdout.split(" ", 1) == ["True", f"{copy / 'bettong' / '__init__.py'}\n"], done.stderr


@BOTH
def test_no_file_and_no_environment_is_touched(
    workers: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    for name in ("HOME", "TMPDIR"):
        monkeypatch.setenv(name, str(tmp_path))
    monkeypatch.setenv("WIDGET_TOKEN", SECRET)
    environment, path = dict(os.environ), list(sys.path)
    assert results(workers, "canonical_json", range(10)) == [str(n).encode() for n in range(10)]
    error = failure(workers, "step", [raising(RuntimeError(os.environ["WIDGET_TOKEN"]))])
    assert SECRET not in repr(error.to_dict()) + "".join(capfd.readouterr())
    assert (dict(os.environ), list(sys.path), list(tmp_path.iterdir())) == (environment, path, [])


def test_a_queue_module_of_a_lab_does_not_stop_the_import(tmp_path: Path) -> None:
    (tmp_path / "queue.py").write_text('raise RuntimeError("the lab\'s own module")\n')
    (tmp_path / "lab.py").write_text("import bettong.worker\nprint('imported')\n")
    done = subprocess.run(
        [sys.executable, str(tmp_path / "lab.py")], capture_output=True, text=True, timeout=60
    )
    assert (done.returncode, done.stdout) == (0, "imported\n"), done.stderr


@pytest.mark.parametrize("step", [1, 3, 7, 8, 11, 100])
def test_a_result_is_the_same_however_the_pipe_cuts_it(monkeypatch: pytest.MonkeyPatch, step: int) -> None:
    result = bytes(range(40))
    wire = len(result).to_bytes(8) + result
    pieces = [wire[at : at + step] for at in range(0, len(wire), step)]
    child = SimpleNamespace(job=0, stdout=-1, chunks=[], got=0, size=None)
    done: dict[int, Any] = {}
    monkeypatch.setattr(worker.os, "read", lambda descriptor, most: pieces.pop(0))
    while child.job is not None:
        worker.Pool._read(None, child, done)  # type: ignore[arg-type]
    assert (done, pieces, child.chunks, child.got, child.size) == ({0: result}, [], [], 0, None)
