"""Actors, the hash-chained ledger, resumable run state and verifier attestations."""

import errno
import os
from collections.abc import Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from bettong.canonical import (
    canonical_json_bytes,
    digest_of,
    load_json,
    loads_strict,
    sync_directory,
    utc_now,
    write_atomic,
)
from bettong.errors import PolicyDeniedError, PreconditionError, ValidationError
from bettong.schemas import validate_instance

try:
    import fcntl
except ImportError:  # not a POSIX platform: importing still works, using a Ledger does not
    fcntl = None  # type: ignore[assignment]

ROLES: tuple[str, ...] = ("operator", "verifier", "falsifier", "scaffolder")
STATEMENTS: tuple[str, ...] = (
    "evidence_replayed",
    "second_reader_agrees",
    "regression_passed",
    "coverage_met",
    "contradictions_reviewed",
)

_FIRST_PREV_HASH = "0" * 64
_RESERVED = ("seq", "id", "at", "prev_hash", "hash")
_NOT_IN_ID = ("id", "at", "prev_hash", "hash")


@dataclass(frozen=True)
class Actor:
    """An agent acting in one role during one session. The ids are self-declared, not proven.

    Raises ValidationError (actor_invalid) when role is not in ROLES or an id is not a non-empty string.
    """

    role: str
    agent_id: str
    session_id: str

    def __post_init__(self) -> None:
        """Check the fields. Raises ValidationError (actor_invalid)."""
        ids_ok = all(isinstance(value, str) and value for value in (self.agent_id, self.session_id))
        if self.role not in ROLES or not ids_ok:
            raise ValidationError(
                "actor needs a known role, an agent_id and a session_id",
                code="actor_invalid",
                next_action=f"Use a role from {', '.join(ROLES)} and non-empty agent_id and session_id strings.",
            )

    def to_dict(self) -> dict[str, str]:
        """Return role, agent_id and session_id as a dict."""
        return asdict(self)


class Ledger:
    """An append-only JSONL file of hash-chained events, one canonical JSON object per line.

    A missing file is an empty ledger, but its directory must exist. Every read verifies the whole chain.
    Reads take a shared lock on the file and appends an exclusive one, waiting for other holders.

    Every method that touches the file raises PreconditionError: platform_unsupported (no fcntl), file_missing
    (no such directory), ledger_symlinked, file_unreadable, write_failed, and ledger_torn when the last line
    has no newline. They raise ValidationError (ledger_tampered) when the chain does not verify.
    """

    def __init__(self, path: Path) -> None:
        """Remember path. The file is not opened or created."""
        self.path = path

    def append(
        self, event: Mapping[str, Any], *, expected_head: Mapping[str, Any] | None = None
    ) -> dict[str, Any]:
        """Verify the existing chain, then add event to the end and return the stored record.

        Params: event has investigation, phase, actor (a dict), action and status, and optionally inputs,
        outputs and error. The ledger sets schema, seq, id, at, prev_hash and hash. expected_head is what
        head() returned when the caller decided to append, or {} for an empty ledger; None appends after whatever
        is there.
        Raises the errors listed on the class, PreconditionError (ledger_moved, retryable) when the last event
        is no longer expected_head, and ValidationError: event_field_reserved when event sets a
        chain field, schema_invalid or not_canonical when it is malformed.
        Side effects: creates the file when missing (even if event is then refused), writes one line and
        fsyncs. A failed write is truncated away, so the ledger is left as it was.
        """
        reserved = [name for name in _RESERVED if name in event]
        if reserved:
            raise ValidationError(
                f"event sets fields that only the ledger may set: {', '.join(reserved)}",
                code="event_field_reserved",
                next_action="Remove those fields. The ledger fills them in.",
            )
        with self._locked(write=True) as descriptor:
            events = self._read(descriptor)
            if expected_head is not None and (_head_of(events) or {}) != expected_head:
                raise PreconditionError(
                    f"another event was added to ledger {self.path} in the meantime",
                    code="ledger_moved",
                    next_action="Run the same call again, so that it takes the new events into account.",
                    retryable=True,
                )
            body = {
                "schema": "bettong.ledger-event/2",
                "inputs": {},
                "outputs": {},
                "error": None,
                **event,
                "seq": len(events) + 1,
            }
            record = {
                **body,
                "id": digest_of(body),
                "at": utc_now(),
                "prev_hash": events[-1]["hash"] if events else _FIRST_PREV_HASH,
            }
            record["hash"] = digest_of(record)
            validate_instance("ledger-event", record)
            if not events:
                sync_directory(self.path.parent)  # the file may be new
            line = canonical_json_bytes(record) + b"\n"
            if self._byte_limit is not None and os.fstat(descriptor).st_size + len(line) > self._byte_limit:
                raise self._tampered("append would exceed the ledger byte limit")
            _write_line(descriptor, line)
        return record

    def verify(self, expected_head: Mapping[str, Any] | None = None) -> None:
        """Check every line, and that expected_head ({seq, hash}) is still in the chain at that seq.

        A hash chain cannot show that trailing events were dropped, so pass the head saved in a RunState.
        Events after expected_head are fine. Raises the errors listed on the class. No side effects.
        """
        events = self.events()
        if expected_head is None:
            return
        seq = expected_head.get("seq")
        in_chain = type(seq) is int and {"seq": seq, "hash": expected_head.get("hash")} in (
            {"seq": event["seq"], "hash": event["hash"]} for event in events
        )
        if not in_chain:
            raise self._tampered(f"expected head at seq {seq!r} is not among the {len(events)} events")

    def events(self) -> list[dict[str, Any]]:
        """Return all events in order, verified. Raises the errors listed on the class. No side effects."""
        try:
            with self._locked(write=False) as descriptor:
                return self._read(descriptor)
        except PreconditionError as error:
            if error.code == "file_missing" and self.path.parent.is_dir():
                return []
            raise

    @contextmanager
    def unchanged(self, expected: Mapping[str, Any]) -> Iterator[None]:
        """Hold the verified ledger still during the final output write, or raise ledger_moved."""
        with self._locked(write=False) as descriptor:
            if (_head_of(self._read(descriptor)) or {}) != expected:
                raise PreconditionError(
                    "the ledger changed before export",
                    code="ledger_moved",
                    next_action="Evaluate the current edition again.",
                    retryable=True,
                )
            yield

    def head(self) -> dict[str, Any] | None:
        """Return {seq, hash} of the last event, as RunState.ledger_head stores it, or None when empty.

        Verifies the chain. Raises the errors listed on the class. No side effects.
        """
        return _head_of(self.events())

    @contextmanager
    def _locked(self, *, write: bool) -> Iterator[int]:
        if fcntl is None:
            raise PreconditionError(
                "the ledger needs POSIX file locks, which this platform lacks",
                code="platform_unsupported",
                next_action="Run Bettong on Linux or macOS.",
            )
        flags = os.O_RDWR | os.O_APPEND | os.O_CREAT if write else os.O_RDONLY
        try:
            descriptor = os.open(self.path, flags | os.O_NOFOLLOW, 0o666)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
                yield descriptor
            finally:
                os.close(descriptor)
        except FileNotFoundError as error:
            raise PreconditionError(
                f"no ledger file or directory at {self.path}",
                code="file_missing",
                next_action="Create the ledger's parent directory or correct the path.",
            ) from error
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise PreconditionError(
                    f"ledger path is a symlink: {self.path}",
                    code="ledger_symlinked",
                    next_action="Use the path of the real ledger file.",
                ) from error
            raise PreconditionError(
                f"cannot {'write' if write else 'read'} ledger {self.path}: {error.strerror}",
                code="write_failed" if write else "file_unreadable",
                next_action="Check that the path is a regular file, its permissions and the free disk space.",
            ) from error

    _byte_limit: int | None = None

    def _read(self, descriptor: int) -> list[dict[str, Any]]:
        with open(descriptor, "rb", closefd=False) as handle:
            data = handle.read() if self._byte_limit is None else handle.read(self._byte_limit + 1)
            if self._byte_limit is not None and len(data) > self._byte_limit:
                raise self._tampered("ledger exceeds byte limit")
        *lines, tail = data.split(b"\n")
        if tail:
            complete = len(data) - len(tail)
            raise PreconditionError(
                f"ledger {self.path} ends in a partial line; its complete lines are the first {complete} bytes",
                code="ledger_torn",
                next_action=f"An append was interrupted. Copy the file aside, truncate it to {complete} bytes and "
                "change nothing before that point. Verify it against the ledger_head in the last saved RunState, "
                "then append the interrupted event again.",
            )
        events: list[dict[str, Any]] = []
        prev_hash = _FIRST_PREV_HASH
        for number, line in enumerate(lines, start=1):
            try:
                event = loads_strict(line)
                validate_instance("ledger-event", event)
                canonical = canonical_json_bytes(event)
            except ValidationError as error:
                raise self._tampered(f"line {number}: {error.message}") from error
            wrong = {
                "encoding": canonical != line,
                "seq": event["seq"] != number,
                "id": event["id"] != digest_of(_without(event, *_NOT_IN_ID)),
                "prev_hash": event["prev_hash"] != prev_hash,
                "hash": event["hash"] != digest_of(_without(event, "hash")),
            }
            if any(wrong.values()):
                names = ", ".join(name for name in wrong if wrong[name])
                raise self._tampered(f"line {number}: wrong {names}")
            events.append(event)
            prev_hash = event["hash"]
        return events

    def _tampered(self, detail: str) -> ValidationError:
        return ValidationError(
            f"ledger {self.path} does not verify: {detail}",
            code="ledger_tampered",
            next_action="Stop using this ledger. Restore the last committed or backed-up copy that verifies. "
            "Do not edit or re-hash events.",
        )


def _head_of(events: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    return {"seq": events[-1]["seq"], "hash": events[-1]["hash"]} if events else None


def _without(event: Mapping[str, Any], *names: str) -> dict[str, Any]:
    return {key: value for key, value in event.items() if key not in names}


def _write_line(descriptor: int, line: bytes) -> None:
    length = os.fstat(descriptor).st_size
    try:
        while line:
            line = line[os.write(descriptor, line) :]
        os.fsync(descriptor)
    except BaseException:
        os.ftruncate(descriptor, length)
        raise


def _zero_counters() -> dict[str, int]:
    return {"total_bytes": 0, "objects": 0, "runtime_seconds": 0, "solver_calls": 0}


@dataclass
class RunState:
    """A checkpoint from which any later session can resume, together with the ledger.

    Fields: digests maps names to SHA-256; counters holds total_bytes, objects, runtime_seconds and
    solver_calls; ledger_head is Ledger.head() at the checkpoint. The caller sets every field.
    """

    investigation: str
    contract_content_sha256: str
    phase: str = ""
    digests: dict[str, str] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=_zero_counters)
    ledger_head: dict[str, Any] | None = None

    def save(self, path: Path) -> None:
        """Validate the state, then write it to path atomically as canonical JSON.

        Raises ValidationError (schema_invalid), before anything is written, and PreconditionError
        (write_failed). Side effects: replaces the file at path.
        """
        payload = {"schema": "bettong.run-state/2", **asdict(self)}
        validate_instance("run-state", payload)
        write_atomic(path, canonical_json_bytes(payload))

    @classmethod
    def load(cls, path: Path, ledger: Ledger | None = None) -> "RunState":
        """Read a saved state and, when ledger is given, verify the ledger against its ledger_head.

        Raises PreconditionError (file_missing, file_unreadable), ValidationError (invalid_json,
        schema_invalid), and the errors listed on Ledger. No side effects.
        """
        payload = load_json(path)
        validate_instance("run-state", payload)
        state = cls(**_without(payload, "schema"))
        if ledger is not None:
            ledger.verify(state.ledger_head)
        return state


def build_attestation(
    *,
    subject_digest: str,
    actor: Actor,
    statements: Sequence[str],
    ledger_ref: str,
    finding_counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Return an attestation record by actor about subject_digest, stamped with the current time.

    Params: statements are the checks the verifier has just passed, from STATEMENTS; finding_counts supplies the numbers of recorded rulings. ledger_ref names the
    ledger event that recorded them. A subset of STATEMENTS can be built, but
    verify_attestation refuses one that lacks a statement it is asked for.
    Raises PolicyDeniedError (not_verifier) and ValidationError (schema_invalid). No side effects.
    """
    _require_verifier(actor.role)
    attestation = {
        "schema": "bettong.attestation/3",
        "subject_digest": subject_digest,
        "actor": actor.to_dict(),
        "statements": list(statements),
        "finding_counts": dict(finding_counts or {}),
        "ledger_ref": ledger_ref,
        "at": utc_now(),
    }
    validate_instance("attestation", attestation)
    return attestation


def verify_attestation(
    attestation: Mapping[str, Any],
    *,
    subject_digest: str,
    operator_session_ids: Collection[str],
    statements: Collection[str] = STATEMENTS,
) -> None:
    """Check that a verifier, in a session no operator used, attested statements about subject_digest.

    Params: operator_session_ids are the sessions that operated on the subject, taken from the ledger;
    statements are those needed, and extra ones attested are accepted.
    Raises ValidationError: schema_invalid, attestation_subject_mismatch, attestation_incomplete.
    Raises PolicyDeniedError: not_verifier, same_session, and operator_unknown when operator_session_ids is
    empty, a bare string, or has an entry that is not a non-empty string, because separation cannot then be
    shown. No side effects.
    """
    actor = attestation.get("actor") if isinstance(attestation, dict) else None
    if isinstance(actor, dict) and "role" in actor:
        _require_verifier(actor["role"])  # before the schema, which would report only schema_invalid
    validate_instance("attestation", attestation)
    if attestation["subject_digest"] != subject_digest:
        raise ValidationError(
            "the attestation is about a different subject",
            code="attestation_subject_mismatch",
            next_action="Have a verifier re-run the checks and attest the current subject digest.",
        )
    # Copied once: a generator would be used up by the first check and hide the operator's session.
    sessions = [] if isinstance(operator_session_ids, str) else list(operator_session_ids or ())
    if not sessions or not all(isinstance(session, str) and session for session in sessions):
        raise PolicyDeniedError(
            "the operator sessions are not known, so separation of duties cannot be shown",
            code="operator_unknown",
            next_action="Supply the operator session ids recorded in the ledger for this subject.",
        )
    if attestation["actor"]["session_id"] in sessions:
        raise PolicyDeniedError(
            "the attesting session also operated on this subject",
            code="same_session",
            next_action="Have a verifier run attest_publication again in a fresh session, one that does nothing "
            "else in this investigation.",
        )
    missing = [name for name in statements if name not in attestation["statements"]]
    if missing:
        raise ValidationError(
            f"the attestation lacks statements: {', '.join(missing)}",
            code="attestation_incomplete",
            next_action="Have a verifier pass the missing checks and issue a new attestation.",
        )


def _require_verifier(role: object) -> None:
    if role != "verifier":
        raise PolicyDeniedError(
            "only an actor in the verifier role can attest",
            code="not_verifier",
            next_action="Have an agent in the verifier role, in its own session, attest.",
        )
