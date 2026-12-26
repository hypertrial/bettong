"""Bridge to an external re-decider, a lab's or that of lean/, and the rule for combining verdicts."""

import contextlib
import hashlib
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from collections.abc import Mapping, Sequence
from functools import partial
from typing import Any, Protocol

from bettong.errors import BlockedError, PreconditionError, ValidationError
from bettong.solver import DECISIVE, SolverResult, Verdict, check_timeout

_MAX_OUTPUT_BYTES = 1 << 20
_ENVIRONMENT = ("PATH", "HOME", "LANG")
_running: set[subprocess.Popen[bytes]] = set()  # started and not yet reaped
_starting = threading.Lock()  # held from before a program starts until it is in _running


class LeanAdapter(Protocol):
    """Lab code that translates between claims and the text its re-decider reads and writes."""

    def serialize(self, claim: Mapping[str, Any]) -> str:
        """Return the text to give the re-decider on stdin.

        In the pipeline, claim is the checker's ClaimResult without population, which sealed records do not hold,
        and with "reported", the published values as Bettong read them.
        """
        ...

    def parse(self, stdout: str) -> Verdict:
        """Return the verdict in the re-decider's output, or raise when there is none."""
        ...


def is_command(command: object) -> bool:
    """Tell whether command is a binary and its arguments as separate strings, never a shell line."""
    return (
        not isinstance(command, str)
        and isinstance(command, Sequence)
        and bool(command)
        and all(isinstance(part, str) and "\0" not in part for part in command)
        and bool(command[0])
    )


def check_program(command: Sequence[str], sha256: str) -> str:
    """Return the absolute path of the file that command's first word leads to, after checking its SHA-256. Start
    that path, so that what runs is what was hashed.

    For an interpreter that is the interpreter's hash, not the script's: command must name the checker itself.
    Raises PreconditionError (redecider_missing: not found or not readable) and ValidationError (command_changed).
    No side effects.
    """
    found = shutil.which(command[0])
    try:
        if found is None:
            raise FileNotFoundError(command[0])
        with open(found, "rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as error:
        raise _not_started(error) from error
    if digest != sha256:
        raise ValidationError(
            "the program of solver.independent.command is not the one in the contract",
            code="command_changed",
            next_action="Restore the program, or list its new command_sha256 in a new contract version.",
        )
    return os.path.abspath(found)


def _not_started(error: OSError) -> PreconditionError:
    return PreconditionError(
        f"the re-decider could not be started ({type(error).__name__})",
        code="redecider_missing",
        next_action="Build or install the binary named by the contract's independent command.",
    )


def kill_group(group: int) -> None:
    """Send SIGKILL to every process of the group, if any is left. Side effects: kills them."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(group, signal.SIGKILL)


def _error(detail: str) -> SolverResult:
    return SolverResult(Verdict.ERROR, detail, "lean")


class LeanBridge:
    """Runs a pinned re-decider, Lean or any other binary, once per claim."""

    def __init__(self, command: Sequence[str], timeout_seconds: float, adapter: LeanAdapter) -> None:
        """Store the settings; nothing runs yet.

        Params: command is the binary and its arguments, never a shell line; timeout_seconds limits one
        run; adapter translates. Raises ValidationError (invalid_command, invalid_timeout).
        """
        if not is_command(command):
            raise ValidationError(
                "re-decider command is not a list of strings starting with a binary",
                code="invalid_command",
                next_action="Supply the binary and each argument as separate strings.",
            )
        check_timeout(timeout_seconds)
        self.command = tuple(command)
        self.timeout_seconds = timeout_seconds
        self.adapter = adapter

    def decide(self, claim: Mapping[str, Any]) -> SolverResult:
        """Run the re-decider on claim and return its verdict, with engine "lean".

        Only exit status 0 with output the adapter turns into a Verdict counts. A run past the timeout is
        killed, with the processes it started, and is TIMEOUT. An adapter exception, another exit status,
        output over 1 MiB, or a parse result that is not a Verdict is ERROR. Output is never quoted in the
        detail, and stderr is discarded.

        Raises PreconditionError (redecider_missing) when the binary is absent or cannot be executed.
        Side effects: one subprocess, given only PATH, HOME and LANG, and a temporary file for its stdin.
        """
        try:
            payload = self.adapter.serialize(claim).encode("utf-8")
        except Exception as error:
            return _error(f"adapter could not serialise the claim ({type(error).__name__})")
        status, output = _run(self.command, self.timeout_seconds, payload)
        if status is None:
            return SolverResult(Verdict.TIMEOUT, f"no answer within {self.timeout_seconds} seconds", "lean")
        if len(output) > _MAX_OUTPUT_BYTES:
            return _error(f"re-decider wrote more than {_MAX_OUTPUT_BYTES} bytes")
        if status != 0:
            return _error(f"re-decider exit status {status}")
        try:
            verdict = self.adapter.parse(output.decode("utf-8"))
        except Exception as error:
            return _error(f"adapter could not parse the output ({type(error).__name__})")
        if not isinstance(verdict, Verdict):
            return _error(f"adapter returned {type(verdict).__name__}, not a Verdict")
        return SolverResult(verdict, engine="lean")


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    if process.returncode is None:  # not reaped yet, so the group id is still this one
        # shortcut: a descendant in a session of its own survives, and delays decide past the
        # timeout while it holds stdout open; add a pid sandbox if one ever does
        kill_group(process.pid)


def kill_running() -> None:
    """Kill every program that runs now, with its group, for a process that is about to end: the timer that would
    have done it ends with the process, and no program starts afterwards. Not for the main thread while it is
    inside _run, which would wait for itself.
    """
    _starting.acquire()  # never released
    for process in list(_running):
        _kill_group(process)


def _run(command: Sequence[str], timeout_seconds: float, payload: bytes) -> tuple[int | None, bytes]:
    """Return the exit status, None after a timeout, and at most one byte over the output limit."""
    try:
        with tempfile.TemporaryFile() as stdin:
            stdin.write(payload)
            stdin.seek(0)
            with _starting:
                process = subprocess.Popen(
                    command,
                    stdin=stdin,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env={name: os.environ[name] for name in _ENVIRONMENT if name in os.environ},
                    start_new_session=True,
                )
                _running.add(process)
    except OSError as error:
        raise _not_started(error) from error

    kill = partial(_kill_group, process)
    expired = threading.Event()

    def expire() -> None:
        expired.set()
        kill()

    timer = threading.Timer(min(timeout_seconds, threading.TIMEOUT_MAX), expire)
    timer.daemon = True
    assert process.stdout is not None
    output = b""
    try:
        timer.start()
        with process.stdout as stdout:
            output = stdout.read(_MAX_OUTPUT_BYTES + 1)
        if len(output) <= _MAX_OUTPUT_BYTES:
            process.wait()
    finally:
        timer.cancel()
        kill()
        process.wait()
        _running.discard(process)
    return (None if expired.is_set() else process.returncode), output


def check_lines(command: Sequence[str], timeout_seconds: float, lines: Sequence[bytes]) -> list[bool]:
    """Ask the checker of lean/ (bettong-check), or a program that speaks its lines, one process for all of them.

    Returns one answer for each line, in order: True for "true". The process is run as LeanBridge.decide runs
    its own. Raises PreconditionError (redecider_missing), and BlockedError (redecider_failed) past the timeout,
    on another exit status, or unless there is exactly one "true" or "false" for each line.
    """
    status, output = _run(command, timeout_seconds, b"".join(line + b"\n" for line in lines))
    answers = output.splitlines()
    if status != 0 or len(answers) != len(lines) or not set(answers) <= {b"true", b"false"}:
        found = f"exit status {status}" if status else "not one answer for each question"
        raise BlockedError(
            f"the re-decider gave no answers: {'no answer in time' if status is None else found}",
            code="redecider_failed",
            next_action="Check solver.independent.command and timeout_seconds, then run the phase again.",
        )
    return [answer == b"true" for answer in answers]


def check_agreement(results: Mapping[str, Verdict]) -> Verdict:
    """Return the one verdict that the results of several methods, keyed by method name, support.

    No results, any ERROR, anything that is not a verdict, or SAT beside UNSAT is ERROR. Otherwise an
    undecided method wins (TIMEOUT, then UNKNOWN, then UNAVAILABLE). Otherwise all agree.
    """
    if not all(isinstance(verdict, str) for verdict in results.values()):
        return Verdict.ERROR
    verdicts = set(results.values())
    if not verdicts or not verdicts <= set(Verdict) or Verdict.ERROR in verdicts or verdicts >= DECISIVE:
        return Verdict.ERROR
    for undecided in (Verdict.TIMEOUT, Verdict.UNKNOWN, Verdict.UNAVAILABLE):
        if undecided in verdicts:
            return undecided
    return Verdict(verdicts.pop())
