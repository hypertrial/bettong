"""Bridge to an external re-decider, a lab's or that of lean/, and the rule for combining verdicts."""

import contextlib
import hashlib
import os
import select
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from types import FrameType
from typing import Any, Protocol

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, verify_seal
from bettong.errors import BlockedError, PreconditionError, ValidationError
from bettong.solver import DECISIVE, SolverResult, Verdict, check_timeout

_MAX_OUTPUT_BYTES = 1 << 20
_ENVIRONMENT = ("PATH", "HOME", "LANG")
_running: dict[subprocess.Popen[bytes], threading.Lock] = {}  # started and not yet reaped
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
        killed with its process group and is TIMEOUT. An adapter exception, another exit status,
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


def wait_for_exit(process: subprocess.Popen[bytes], timeout: float | None) -> bool:
    """Observe child exit without reaping it; the caller must not concurrently reap the child."""
    # Python 3.12 has waitid on Linux and kqueue on macOS. Keep feature detection for other Unix hosts.
    if sys.platform == "linux" or (sys.platform != "darwin" and hasattr(os, "waitid")):
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            flags = os.WEXITED | os.WNOWAIT
            if deadline is not None:
                flags |= os.WNOHANG
            if os.waitid(os.P_PID, process.pid, flags) is not None:
                return True
            assert deadline is not None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(remaining, 0.01))
    # kqueue reports exit without consuming the wait status on macOS.
    with contextlib.closing(select.kqueue()) as queue:
        event = select.kevent(
            process.pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT
        )
        try:
            return bool(queue.control([event], 1, timeout))
        except ProcessLookupError:
            # The child exited before registration. It cannot be reused before it is reaped.
            return True


def kill_running() -> None:
    """Kill running programs and their groups before this worker exits."""
    _starting.acquire()  # never released: shutdown must not admit a new program
    for process, lock in list(_running.items()):
        with lock:
            if process.returncode is None:
                kill_group(process.pid)


@contextlib.contextmanager
def _defer_interrupt() -> Iterator[None]:
    """Let the caller take ownership of a new child before delivering Ctrl-C.

    Only the main thread handles Python signals. Blocking SIGINT at the OS level
    would also block it in the external program after exec.
    """
    before = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is not threading.main_thread() or not callable(before):
        yield
        return

    pending: list[FrameType | None] = []

    def defer(number: int, frame: FrameType | None) -> None:
        pending[:] = [frame]

    try:
        signal.signal(signal.SIGINT, defer)
        yield
    finally:
        signal.signal(signal.SIGINT, before)
        if pending:
            before(signal.SIGINT, pending.pop())


def _run(
    command: Sequence[str],
    timeout_seconds: float,
    payload: bytes,
    *,
    reject_stderr: bool = False,
    deadline: float | None = None,
) -> tuple[int | None, bytes]:
    """Return the exit status, None after a timeout, and at most one byte over the output limit."""
    if deadline is None and reject_stderr:
        deadline = time.monotonic() + timeout_seconds
    exited = threading.Event()
    errors: list[BaseException] = []
    lock = threading.Lock()

    def observe() -> None:
        assert process is not None
        try:
            wait_for_exit(process, None)
        except BaseException as error:
            errors.append(error)
        finally:
            with lock:
                kill_group(process.pid)
                exited.set()

    process = None
    observer = None
    output = bytearray()
    expired = False
    try:
        try:
            with tempfile.TemporaryFile() as stdin:
                stdin.write(payload)
                stdin.seek(0)
                with _defer_interrupt():
                    wait = -1.0 if deadline is None else max(0.0, deadline - time.monotonic())
                    if not _starting.acquire(timeout=wait):
                        return None, b""
                    try:
                        if deadline is not None and time.monotonic() >= deadline:
                            return None, b""
                        process = subprocess.Popen(
                            command,
                            stdin=stdin,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE if reject_stderr else subprocess.DEVNULL,
                            env={name: os.environ[name] for name in _ENVIRONMENT if name in os.environ},
                            start_new_session=True,
                        )
                        _running[process] = lock
                    finally:
                        _starting.release()
        except OSError as error:
            raise _not_started(error) from error
        observer = threading.Thread(target=observe, daemon=True)
        with _defer_interrupt():
            observer.start()
        assert process.stdout is not None
        if deadline is None:
            deadline = time.monotonic() + timeout_seconds
        descriptor = process.stdout.fileno()
        os.set_blocking(descriptor, False)
        if process.stderr is not None:
            os.set_blocking(process.stderr.fileno(), False)
        with selectors.DefaultSelector() as selector:
            selector.register(descriptor, selectors.EVENT_READ)
            if process.stderr is not None:
                selector.register(process.stderr.fileno(), selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 and not exited.is_set():
                    expired = True
                    break
                events = selector.select(max(0, min(remaining, 0.02))) if selector.get_map() else []
                for key, _ in events:
                    if key.fd != descriptor:
                        if os.read(key.fd, 1):
                            raise BlockedError("Unexpected checker diagnostics.", code="conclusion_protocol")
                        selector.unregister(key.fd)
                if any(key.fd == descriptor for key, _ in events):
                    try:
                        chunk = os.read(descriptor, _MAX_OUTPUT_BYTES + 1 - len(output))
                    except BlockingIOError:
                        chunk = None
                    if chunk:
                        output.extend(chunk)
                        if len(output) > _MAX_OUTPUT_BYTES:
                            break
                    elif chunk == b"":
                        selector.unregister(descriptor)
                elif not selector.get_map():
                    exited.wait(max(0, min(remaining, 0.02)))
                if exited.is_set():
                    if process.stderr is not None and process.stderr.read(1):
                        raise BlockedError("Unexpected checker diagnostics.", code="conclusion_protocol")
                    # Drain only bytes already available; an escaped descendant may retain the pipe.
                    while len(output) <= _MAX_OUTPUT_BYTES:
                        try:
                            chunk = os.read(descriptor, _MAX_OUTPUT_BYTES + 1 - len(output))
                        except BlockingIOError:
                            break
                        if not chunk:
                            break
                        output.extend(chunk)
                    break
    finally:
        if process is not None:
            with lock:
                kill_group(process.pid)
            if observer is not None and observer.ident is not None:
                observer.join()
            with lock:
                process.wait()
                _running.pop(process, None)
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()
    if errors:
        raise errors[0]
    return (None if expired else process.returncode), bytes(output)


class CheckerTimeout(BlockedError):
    """No response before the deadline. Preserve the existing bridge error code."""


def check_lines(command: Sequence[str], timeout_seconds: float, lines: Sequence[bytes]) -> list[bool]:
    """Ask the checker of lean/ (bettong-check), or a program that speaks its lines, one process for all of them.

    Returns one answer for each line, in order: True for "true". The process is run as LeanBridge.decide runs
    its own. Raises PreconditionError (redecider_missing), and BlockedError (redecider_failed) past the timeout,
    on another exit status, or unless there is exactly one "true" or "false" for each line.
    The bundled --batch-v1 mode instead requires every complete frame echoed with a true answer.
    """
    status, output = _run(command, timeout_seconds, b"".join(line + b"\n" for line in lines))
    if command and command[-1] == "--batch-v1" and status == 0:
        # The trusted checker echoes the full ordered frame, even for equal questions.
        expected = b"".join(line + b"\ttrue\n" for line in lines)
        if len(output) > _MAX_OUTPUT_BYTES or output != expected:
            raise BlockedError("Invalid or rejected proof batch.", code="redecider_failed")
        return [True] * len(lines)
    answers = output.splitlines()
    if status != 0 or len(answers) != len(lines) or not set(answers) <= {b"true", b"false"}:
        found = f"exit status {status}" if status else "not one answer for each question"
        error = CheckerTimeout if status is None else BlockedError
        raise error(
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


_CONCLUSION_REFUSALS = frozenset(
    {
        "conclusion_limit",
        "conclusion_invalid",
        "conclusion_unsupported",
        "conclusion_binding",
        "conclusion_roster",
        "conclusion_evidence_invalid",
    }
)


def _frame_object(frame: bytes, code: str) -> dict[str, Any]:
    try:
        record = loads_strict(frame)
        if type(record) is dict and canonical_json_bytes(record) + b"\n" == frame:
            return record
    except (ValidationError, ValueError, RecursionError):
        pass
    raise BlockedError("Invalid canonical checker frame.", code=code)


def _conclusion_frames(
    path: str, checker_sha256: str, frames: Sequence[bytes], timeout_ms: int
) -> list[dict[str, Any]]:
    """Exchange already authorized frames under one inclusive byte and time reservation.

    Internal transport only. The trusted host owns the installation pin, freeze, request
    validation, external authority and durable receipt. No response here is a grant.
    """
    started = time.monotonic()
    if type(timeout_ms) is not int or not 0 < timeout_ms <= 60000 or not 1 <= len(frames) <= 64:
        raise BlockedError("Invalid checker reservation.", code="conclusion_limit")
    deadline = started + timeout_ms / 1000
    payload = bytearray()
    expected = []
    seen = set()
    for frame in frames:
        if type(frame) is not bytes or len(payload) + len(frame) > 2097152:
            raise BlockedError("Request exceeds transport limit.", code="conclusion_limit")
        item = _frame_object(frame, "conclusion_invalid")
        limits = item.get("limits")
        if type(limits) is not dict or type(item.get("claim")) is not dict:
            raise BlockedError("Missing checker bindings.", code="conclusion_invalid")
        for name, cap in (
            ("max_request_bytes", 2097152),
            ("max_response_bytes", _MAX_OUTPUT_BYTES),
            ("max_check_work", 1000000),
            ("timeout_ms", 60000),
        ):
            if type(limits.get(name)) is not int or not 0 < limits[name] <= cap:
                raise BlockedError("Invalid checker limits.", code="conclusion_limit")
        if len(frame) > limits["max_request_bytes"] or timeout_ms > limits["timeout_ms"]:
            raise BlockedError("Request exceeds reservation.", code="conclusion_limit")
        if item.get("schema") != "bettong.conclusion-request/1" or item.get("semantics") != "joint-linear/1":
            raise BlockedError("Unsupported request.", code="conclusion_unsupported")
        if not verify_seal(item) or item["digest"] in seen:
            raise BlockedError("Unbound or repeated request.", code="conclusion_binding")
        seen.add(item["digest"])
        expected.append((item["digest"], digest_of(item["claim"]), limits))
        payload.extend(frame)
    if not os.path.isabs(path):
        raise BlockedError("Checker requires an absolute path.", code="conclusion_installation")
    try:
        program = check_program([path], checker_sha256)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CheckerTimeout("Checker deadline expired.", code="conclusion_checker_timeout")
        status, output = _run(
            [program, "--conclusions-v1"], remaining, bytes(payload), reject_stderr=True, deadline=deadline
        )
        if status is None or time.monotonic() > deadline:
            raise CheckerTimeout("Checker deadline expired.", code="conclusion_checker_timeout")
        check_program([path], checker_sha256)
    except PreconditionError:
        raise BlockedError("Checker unavailable.", code="conclusion_checker_unavailable") from None
    except ValidationError:
        raise BlockedError("Changed checker.", code="conclusion_installation") from None
    # The conclusion executable uses exit 65 only when no bounded reply fits.
    if (status == 65 and not output) or len(output) > _MAX_OUTPUT_BYTES:
        raise BlockedError("Checker output exceeded limit.", code="conclusion_limit")
    if status != 0 or not output.endswith(b"\n") or output.count(b"\n") != len(expected):
        raise BlockedError("Invalid checker invocation.", code="conclusion_protocol")
    replies = []
    for line, (request, claim, limits) in zip(output[:-1].split(b"\n"), expected, strict=True):
        if len(line) + 1 > limits["max_response_bytes"]:
            raise BlockedError("Checker frame exceeded limit.", code="conclusion_limit")
        reply = _frame_object(line + b"\n", "conclusion_protocol")
        if (
            set(reply)
            != {
                "schema",
                "semantics",
                "request_digest",
                "claim_digest",
                "accepted",
                "reason",
                "work",
                "digest",
            }
            or reply["schema"] != "bettong.conclusion-response/1"
            or reply["semantics"] != "joint-linear/1"
            or type(reply["work"]) is not int
            or reply["work"] < 0
            or type(reply["accepted"]) is not bool
            or (
                reply["reason"] is not None
                if reply["accepted"]
                else type(reply["reason"]) is not str or reply["reason"] not in _CONCLUSION_REFUSALS
            )
        ):
            raise BlockedError("Invalid checker response.", code="conclusion_protocol")
        if reply["work"] > limits["max_check_work"]:
            raise BlockedError("Checker work exceeded limit.", code="conclusion_limit")
        if not verify_seal(reply) or reply["request_digest"] != request or reply["claim_digest"] != claim:
            raise BlockedError("Mismatched checker response.", code="conclusion_binding")
        replies.append(reply)
    if time.monotonic() > deadline:
        raise CheckerTimeout("Checker deadline expired.", code="conclusion_checker_timeout")
    return replies
