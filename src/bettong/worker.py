"""Run Bettong's own tasks, in order, in this process or in a pool of child processes that import Bettong only.

The wire is length-prefixed pickles, written by Bettong to its own child and back. A request names a function;
a reply is (True, result) or (False, BettongError). Jobs and results hold only built-in types, Counter,
Fraction and Bettong's own classes: a lab's class would mean one thing in this process and nothing in a child.
"""

import contextlib
import importlib
import io
import os
import pickle
import selectors
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Iterable, Iterator
from typing import Any

import bettong
from bettong import leanbridge
from bettong.canonical import canonical_json_bytes
from bettong.errors import BettongError, BlockedError, ValidationError
from bettong.rules import Rules, compile_rules

# What a pool may run. Each function takes what setup returned (None without one) and then its job.
TASKS: dict[str, str] = {
    "canonical_json": "bettong.worker:_canonical_json",
    "check_pack": "bettong.evidence:_check_pack_task",
    "compile_rules": "bettong.worker:_compile_rules",
    "decide_pack": "bettong.pipeline:_decide_pack_task",
}
MAX_WORKERS = 256
_GRACE_SECONDS = 1.0
_FEW = 4  # fewer packs than this are done sooner in this process than processes are started
_PROTOCOL = pickle.HIGHEST_PROTOCOL
# What a child runs, with the parent's bettong/__init__.py and then its import path as arguments. -I keeps
# PYTHONPATH, the working folder and the user's site folder out; the parent's path comes after the standard
# library and site-packages, so that no file on it stands in for one of theirs.
_BOOT = """
import importlib.util, sys
sys.path += sys.argv[2:]
spec = importlib.util.spec_from_file_location("bettong", sys.argv[1])
sys.modules["bettong"] = module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
from bettong.worker import serve
serve()
"""
# What compiled rules hold besides built-in types and Bettong's own classes.
_VALUES = {("collections", "Counter"), ("fractions", "Fraction")}


def _canonical_json(state: Any, value: Any) -> bytes:
    return canonical_json_bytes(value)


def _compile_rules(state: Any, value: Any) -> Rules:
    return compile_rules(value["tables"], value["claims"])


def _internal(message: str) -> BettongError:
    return BettongError(message, code="internal", next_action="Report the error.")


def _worker_failed() -> BlockedError:
    return BlockedError(
        "a worker process ended without an answer",
        code="worker_failed",
        next_action="Run the command again.",
        retryable=True,
    )


def _target(name: str) -> str:
    if name not in TASKS:
        raise _internal("the task is not in the table of tasks")
    return TASKS[name]


class _PlainUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:
        ours = module == "bettong" or module.startswith("bettong.")
        # A dotted name or a function would reach past the classes, to eval, getattr or os.
        if "." not in name and (ours or module == "builtins" or (module, name) in _VALUES):
            found = super().find_class(module, name)
            if isinstance(found, type):
                return found
        raise _internal("a job or a result holds a class that is not Bettong's")


def loads_plain(data: bytes | bytearray) -> Any:
    """Unpickle what Bettong itself pickled: built-in types, Counter, Fraction and its own classes, and no other."""
    return _PlainUnpickler(io.BytesIO(data)).load()


def _call(request: bytes, state: Any) -> tuple[bool, Any]:
    try:
        target, argument = loads_plain(request)
        module, _, name = target.partition(":")
        return True, getattr(importlib.import_module(module), name)(state, argument)
    except KeyboardInterrupt:
        raise
    except BettongError as error:
        return False, error
    except BaseException as error:
        return False, _internal(f"a worker task raised {type(error).__name__}")


def _encode(outcome: tuple[bool, Any]) -> bytes:
    try:
        return pickle.dumps(outcome, _PROTOCOL)
    except Exception as error:
        failure = _internal(f"the outcome of a task could not be sent ({type(error).__name__})")
        return pickle.dumps((False, failure), _PROTOCOL)


class _Runner:
    """What one process holds, child or parent: what setup returned, or the reply that says why it failed."""

    def __init__(self, setup: bytes) -> None:
        ok, value = _call(setup, None) if setup else (True, None)
        self.state = value if ok else None
        self.failed = None if ok else _encode((False, value))

    def answer(self, request: bytes) -> bytes:
        return self.failed or _encode(_call(request, self.state))


def serve() -> None:
    """Be a worker: say which version of bettong this is, then take the setup and the jobs from descriptor 0
    and reply on descriptor 1, until the input closes, also in the middle of a job. SIGINT is left to the parent.

    A worker that is stopped (SIGTERM) or that loses its input first kills the programs it runs.

    Side effects: descriptor 0 becomes os.devnull and 1 standard error, so that no print can reach the wire.
    """
    import queue  # only a child needs it: a lab's own queue.py must not stop it from importing bettong

    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGINT})  # the parent starts us with it blocked
    # A handler would run in the main thread, which may be in the middle of starting a program. So SIGTERM only
    # writes its number to a pipe, also while a solver holds the main thread, and another thread ends the process.
    stopped, stop = os.pipe()
    os.set_blocking(stop, False)
    signal.set_wakeup_fd(stop)
    signal.signal(signal.SIGTERM, lambda number, frame: None)

    def end() -> None:
        leanbridge.kill_running()
        os._exit(0)

    def on_stop() -> None:
        os.read(stopped, 1)
        end()

    threading.Thread(target=on_stop, daemon=True).start()
    jobs = os.fdopen(os.dup(0), "rb")
    replies = os.fdopen(os.dup(1), "wb")
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    inbox: queue.SimpleQueue[bytes] = queue.SimpleQueue()

    def send(data: bytes) -> None:
        try:
            replies.write(len(data).to_bytes(8))
            replies.write(data)
            replies.flush()
        except BrokenPipeError:
            os._exit(0)

    def receive() -> None:
        # A thread, so that a parent that was killed is noticed while a job runs.
        try:
            while len(header := jobs.read(8)) == 8:
                inbox.put(jobs.read(int.from_bytes(header)))
        finally:
            end()

    threading.Thread(target=receive, daemon=True).start()
    send(bettong.__version__.encode())
    runner = _Runner(inbox.get())
    while True:
        send(runner.answer(inbox.get()))


@contextlib.contextmanager
def _no_interrupt() -> Iterator[None]:
    """Hold Ctrl-C back, so that no child is started and lost, or left running. A child started inside has
    SIGINT blocked."""
    before = None
    # Only the main thread runs handlers. The mask covers one thread, so there the handler is swapped too.
    if threading.current_thread() is threading.main_thread():
        before = signal.getsignal(signal.SIGINT)  # None: set from C, so it cannot be put back
    came: list[int] = []
    try:
        if before is not None:
            signal.signal(signal.SIGINT, lambda number, _: came.append(number))
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
        try:
            yield
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
    finally:
        if before is not None:
            signal.signal(signal.SIGINT, before)
            if came:
                signal.raise_signal(signal.SIGINT)


class _Child:
    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        assert process.stdin is not None and process.stdout is not None
        self.process = process
        self.stdin, self.stdout = process.stdin.fileno(), process.stdout.fileno()
        self.job: int | None = None
        self.outbox = bytearray()
        self.chunks: list[bytes] = []  # of the result being read, after its length
        self.got = 0  # bytes in chunks
        self.size: int | None = None  # of the result, once its length is read
        self.dead = False


type _Outcomes = dict[int, bytes | bytearray | BaseException]


class Pool:
    """Workers that run tasks of TASKS and give the results back in the order of the jobs. Used once, as a
    context manager; no child outlives it."""

    def __init__(self, workers: int, setup: tuple[str, Any] | None = None) -> None:
        """Store the settings; nothing starts yet.

        Params: workers is the number of child processes; 1 means none, and tasks run in this process, with
        arguments and results copied the same way. setup is a task name and argument, run once in each worker
        as task(None, argument); what it returns is the first argument of every task.
        Raises BettongError (internal) outside 1 to 256 workers or for a setup that is not in TASKS.
        """
        if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:
            raise _internal(f"a pool needs 1 to {MAX_WORKERS} workers")
        self.workers = workers
        self._setup = None if setup is None else (_target(setup[0]), setup[1])
        # Made on entering, and only for children: it holds a descriptor, and a run in this process may be left
        # half done, with nobody to close it.
        self._selector: selectors.BaseSelector
        self._children: list[_Child] = []
        self._runner: _Runner | None = None
        self._entered = self._open = self._busy = False

    def __enter__(self) -> "Pool":
        """Start the workers. Raises BlockedError (worker_failed) when one cannot be started, ends before it
        answers, or greets otherwise than this version of bettong does (not retryable); BettongError (internal)
        on a pool that was entered before."""
        if self._entered:
            raise _internal("a pool can be entered once")
        self._entered = True
        try:
            setup = b"" if self._setup is None else pickle.dumps(self._setup, _PROTOCOL)
            if self.workers == 1:
                self._runner = _Runner(setup)
            else:
                self._selector = selectors.DefaultSelector()
                for _ in range(self.workers):
                    self._start(setup)
                for child in self._children:
                    self._greet(child)
        except BaseException:
            try:
                self.close()
            finally:
                self.close()  # again, when the first was cut short
            raise
        self._open = True
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            self.close()
        finally:
            self.close()  # again, when the first was cut short

    def close(self) -> None:
        """Stop every child (terminate, a short wait, kill), wait for it, and close its pipes."""
        self._open = False
        self._runner = None
        if not self._children:  # nothing that a Ctrl-C could leave behind, so it need not be held back
            if hasattr(self, "_selector"):  # the first child could not be started
                self._selector.close()
            return
        with _no_interrupt():
            # A child leaves the list only after all of this, so that a close that was cut short can be repeated.
            for child in self._children:
                child.process.terminate()
            deadline = time.monotonic() + _GRACE_SECONDS
            for child in self._children:
                try:
                    child.process.wait(max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    child.process.kill()
                    child.process.wait()
                for pipe in (child.process.stdin, child.process.stdout):
                    assert pipe is not None
                    pipe.close()
            self._children.clear()
            self._selector.close()

    def run(self, name: str, jobs: Iterable[Any]) -> Iterator[Any]:
        """Return the results of task name for each of jobs, in the order of the jobs.

        At most 2 * workers jobs are taken from jobs beyond the last result given out. The error raised is that
        of the first job in order that failed: the task's BettongError; BettongError (internal) for any other
        exception of a task; BlockedError (worker_failed, retryable) when a worker ended. An exception of jobs
        itself is raised in its place in that order. An error closes the pool. A run that is left early leaves it
        open, so that nothing is done while the iterator is finalised, where a Ctrl-C would be lost; the next run
        first takes in, and drops, the jobs still under way.
        Raises BettongError (internal) when name is not in TASKS, the pool is not open, or a run is unfinished.
        """
        return self._run(_target(name), jobs)

    def _run(self, target: str, jobs: Iterable[Any]) -> Iterator[Any]:
        if not self._open or self._busy:
            raise _internal("the pool is not open, or a run of it is unfinished")
        self._busy = True
        waiting: deque[tuple[int, bytes]] = deque()
        done: _Outcomes = {}
        taken = given = 0
        more = True
        try:
            while any(child.job is not None for child in self._children):  # of a run that was left early
                self._pump(-1, waiting, {})
            source = iter(jobs)
            while True:
                while more and taken - given < 2 * self.workers:
                    try:
                        job = next(source)
                    except StopIteration:
                        more = False
                        break
                    except Exception as error:
                        done[taken] = error
                        more = False
                    else:
                        try:
                            waiting.append((taken, pickle.dumps((target, job), _PROTOCOL)))
                        except Exception as error:
                            done[taken] = _internal(f"a job could not be sent ({type(error).__name__})")
                    taken += 1
                if given == taken:
                    return
                while True:
                    if not self._open:
                        raise _internal("the pool was closed during a run")
                    self._pump(given, waiting, done)
                    if given in done:
                        break
                outcome = done.pop(given)
                given += 1
                if isinstance(outcome, BaseException):
                    raise outcome
                try:
                    ok, value = loads_plain(outcome)
                except Exception as error:
                    raise _internal(f"a result could not be read ({type(error).__name__})") from None
                if not ok:
                    raise value
                yield value
        except GeneratorExit:
            raise
        except BaseException as error:
            try:
                self.close()
            except KeyboardInterrupt as stop:
                raise stop from error  # the record of a phase takes the error from here (_guarded)
            raise
        finally:
            self._busy = False

    def _pump(self, head: int, waiting: deque[tuple[int, bytes]], done: _Outcomes) -> None:
        """Move the work on: wait for a pipe unless the result of job head is already there."""
        if self._runner is not None:
            if head not in done:
                index, request = waiting.popleft()
                done[index] = self._runner.answer(request)
            return
        self._dispatch(waiting, done)
        for key, events in self._selector.select(0 if head in done else None):
            if events & selectors.EVENT_WRITE:
                self._write(key.data)
            else:
                self._read(key.data, done)
        self._dispatch(waiting, done)

    def _start(self, setup: bytes) -> None:
        path = [entry for entry in sys.path if isinstance(entry, str)]
        # shortcut: a helper that lab code forks without exec holds these pipes, so workers outlive a killed
        # parent until that helper ends; close them in a fork hook if a lab forks such helpers.
        with _no_interrupt():
            try:
                process = subprocess.Popen(
                    [sys.executable, "-I", "-c", _BOOT, bettong.__file__, *path],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    bufsize=0,
                )
            except OSError as error:
                raise _worker_failed() from error
            child = _Child(process)
            self._children.append(child)
        os.set_blocking(child.stdin, False)
        self._selector.register(child.stdout, selectors.EVENT_READ, child)
        self._send(child, setup)

    def _greet(self, child: _Child) -> None:
        # The first frame of a child. Anything else printed before it must not be taken for a length.
        version = bettong.__version__.encode()
        expected = len(version).to_bytes(8) + version
        got = 0
        while got < len(expected):
            chunk = os.read(child.stdout, len(expected) - got)
            if not chunk:
                raise _worker_failed()
            if not expected.startswith(chunk, got):
                raise BlockedError(
                    "a worker process did not greet as this version of bettong does",
                    code="worker_failed",
                    next_action="Keep bettong unchanged while it runs, and Python's start-up quiet.",
                )
            got += len(chunk)

    def _dispatch(self, waiting: deque[tuple[int, bytes]], done: _Outcomes) -> None:
        # One job per child at a time, so a slow job never holds another one back.
        for child in self._children:
            if waiting and child.job is None:
                index, request = waiting.popleft()
                if child.dead:
                    done[index] = _worker_failed()
                else:
                    child.job = index
                    self._send(child, request)

    def _send(self, child: _Child, data: bytes) -> None:
        child.outbox += len(data).to_bytes(8)
        child.outbox += data
        self._write(child)

    def _write(self, child: _Child) -> None:
        if child.dead:
            return
        try:
            with contextlib.suppress(BlockingIOError):
                del child.outbox[: os.write(child.stdin, child.outbox)]
            if child.outbox and child.stdin not in self._selector.get_map():
                # On macOS this raises BrokenPipeError when the child has just ended.
                self._selector.register(child.stdin, selectors.EVENT_WRITE, child)
        except OSError:
            child.process.kill()  # it closed its input; the end of its output reports it
            child.outbox.clear()
        if not child.outbox and child.stdin in self._selector.get_map():
            self._selector.unregister(child.stdin)

    def _read(self, child: _Child, done: _Outcomes) -> None:
        chunk = os.read(
            child.stdout, 1 << 16
        )  # about what a pipe gives; a larger buffer is allocated to shrink
        if not chunk:
            child.dead = True
            for descriptor in (child.stdin, child.stdout):
                if descriptor in self._selector.get_map():
                    self._selector.unregister(descriptor)
            if child.job is not None:
                done[child.job] = _worker_failed()
                child.job = None
            return
        # Chunks joined once: a buffer grown chunk by chunk left freed blocks of many sizes, which macOS kept, so
        # that the main process grew by about a pack for every pack of records.
        child.chunks.append(chunk)
        child.got += len(chunk)
        if child.size is None and child.got >= 8:
            start = b"".join(child.chunks)
            child.size, child.chunks, child.got = int.from_bytes(start[:8]), [start[8:]], child.got - 8
        if child.size is not None and child.got >= child.size:
            assert child.job is not None
            done[child.job], child.job = b"".join(child.chunks), None
            child.chunks, child.got, child.size = [], 0, None


def worker_count(workers: int | None) -> int:
    """Return the number of processes to use: workers, or for None the usable CPUs less two, bounded to 1 through 256.

    Raises ValidationError (usage_invalid) for anything but None or an int from 1 to 256. No side effects.
    """
    if workers is None:
        usable = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else os.cpu_count() or 1
        return min(MAX_WORKERS, max(1, usable - 2))
    if type(workers) is not int or not 1 <= workers <= MAX_WORKERS:  # type(), because True is an int
        raise ValidationError(
            f"workers must be an integer from 1 to {MAX_WORKERS}",
            code="usage_invalid",
            next_action=f"Pass a number from 1 to {MAX_WORKERS}, or leave it out.",
        )
    return workers


class Workers:
    """The processes of one session or call: started by the first run that is long enough to repay them, kept
    for later runs until close(), and started again after an error or close() stopped them. remembered holds
    what the owner keeps of the results for as long as it lives; close() leaves it.
    """

    def __init__(self, count: int = 1) -> None:
        self.count = worker_count(count)
        self.remembered: dict[str, Any] = {}
        self._pool: Pool | None = None

    def run(self, name: str, jobs: Iterable[Any], *, packs: int) -> Iterator[Any]:
        """Return what Pool.run returns. packs, the number of jobs, decides whether processes are used; so does
        a run that is inside another, which works in this process."""
        pool = self._pool if self._pool is not None and self._pool._open else None
        if self.count == 1 or packs < _FEW or (pool is not None and pool._busy):
            with Pool(1) as alone:
                yield from alone.run(name, jobs)
            return
        if pool is None:
            pool = self._pool = Pool(min(self.count, packs)).__enter__()
        yield from pool.run(name, jobs)

    def close(self) -> None:
        """Stop the processes. Safe to call again."""
        if self._pool is not None:
            self._pool.__exit__()
