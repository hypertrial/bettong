"""Ledger chain, tamper and crash behaviour, and resuming from a RunState.

Digests are recomputed here with hashlib and json, not with the code under test. Assertions use error codes only.
"""

import errno
import hashlib
import json
import multiprocessing
import os
from collections.abc import Callable
from multiprocessing import resource_tracker
from pathlib import Path
from typing import Any

import pytest
from instances import DIGEST_A, DIGEST_B, INVESTIGATION, TIMESTAMP, ZERO_DIGEST

from bettong.errors import BettongError, PreconditionError, ValidationError
from bettong.ledger import ROLES, Actor, Ledger, RunState

OPERATOR = Actor("operator", "agent-operator", "session-operator-1")
ERROR = {"code": "source_down", "message": "m", "next_action": "retry", "retryable": True}
CHAIN_FIELDS = {"id", "at", "prev_hash", "hash"}

Event = dict[str, Any]


def event(**fields: Any) -> Event:
    """Return a valid caller event, with fields replaced or added."""
    return {
        "investigation": INVESTIGATION,
        "phase": "freeze",
        "actor": OPERATOR.to_dict(),
        "action": "freeze_contract",
        "status": "ok",
        **fields,
    }


def encode(record: Any) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def digest(record: Event, *left_out: str) -> str:
    return hashlib.sha256(encode({k: v for k, v in record.items() if k not in left_out})).hexdigest()


def rehash(record: Event, **changes: Any) -> Event:
    """Apply changes and recompute only the record's own hash."""
    changed = {**record, **changes}
    return {**changed, "hash": digest(changed, "hash")}


def reseal(record: Event, **changes: Any) -> Event:
    """Apply changes and recompute both the id and the hash, as a careful forger would."""
    changed = {**record, **changes}
    return rehash(changed, id=digest(changed, *CHAIN_FIELDS))


def lines(*records: Event) -> bytes:
    return b"".join(encode(record) + b"\n" for record in records)


def head_of(record: Event) -> Event:
    return {"seq": record["seq"], "hash": record["hash"]}


def assert_code(code: str, kind: type[BettongError], call: Callable[..., Any], *args: Any) -> None:
    with pytest.raises(kind) as info:
        call(*args)
    assert info.value.code == code
    assert info.value.next_action


def assert_refused(ledger: Ledger, code: str, kind: type[BettongError]) -> None:
    """Every read and append is refused with code, and none of them changes the file."""
    before = ledger.path.read_bytes()
    for call in (ledger.verify, ledger.events, ledger.head, lambda: ledger.append(event())):
        assert_code(code, kind, call)
        assert ledger.path.read_bytes() == before


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    """A ledger holding four valid events that differ in action."""
    ledger = Ledger(tmp_path / "ledger.jsonl")
    for number in range(4):
        ledger.append(event(action=f"step-{number}"))
    return ledger


# Chain construction


def test_missing_file_is_an_empty_ledger(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.jsonl")
    ledger.verify()
    assert ledger.events() == []
    assert ledger.head() is None
    assert not ledger.path.exists()


def test_append_builds_the_specified_chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bettong.ledger.utc_now", lambda: TIMESTAMP)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    given = [
        event(inputs={"contract": DIGEST_A}),
        event(status="blocked", error={**ERROR, "message": "caf\u00e9 \u2028"}),
        event(status="failed", error=ERROR, outputs={"report": DIGEST_B}),
    ]
    snapshot = json.dumps(given)
    stored = [ledger.append(item) for item in given]

    assert json.dumps(given) == snapshot  # arguments are not mutated
    previous = ZERO_DIGEST
    for seq, (item, record) in enumerate(zip(given, stored, strict=True), start=1):
        body = {
            "schema": "bettong.ledger-event/1",
            "inputs": {},
            "outputs": {},
            "error": None,
            **item,
            "seq": seq,
        }
        expected = {**body, "id": digest(body), "at": TIMESTAMP, "prev_hash": previous}
        previous = digest(expected)
        assert record == {**expected, "hash": previous}
    assert ledger.path.read_bytes() == lines(*stored)
    assert ledger.events() == stored
    assert ledger.head() == head_of(stored[-1])
    ledger.verify()


# Tampering

TAMPERS: dict[str, Callable[[list[Event]], bytes]] = {
    "edited": lambda e: lines(e[0], {**e[1], "action": "forged"}, *e[2:]),
    "edited, hash recomputed": lambda e: lines(e[0], rehash(e[1], action="forged"), *e[2:]),
    "edited, id and hash recomputed": lambda e: lines(e[0], reseal(e[1], action="forged"), *e[2:]),
    "last edited, hash recomputed": lambda e: lines(*e[:3], rehash(e[3], action="forged")),
    "last time edited": lambda e: lines(*e[:3], {**e[3], "at": TIMESTAMP}),
    "last renumbered": lambda e: lines(*e[:3], reseal(e[3], seq=9)),
    "last relinked": lambda e: lines(*e[:3], reseal(e[3], prev_hash=e[1]["hash"])),
    "last given an unknown field": lambda e: lines(*e[:3], reseal(e[3], note="x")),
    "reordered": lambda e: lines(e[0], e[2], e[1], e[3]),
    "duplicated": lambda e: lines(e[0], e[1], e[1], *e[2:]),
    "last duplicated": lambda e: lines(*e, e[3]),
    "first dropped": lambda e: lines(*e[1:]),
    "middle dropped": lambda e: lines(e[0], *e[2:]),
    "not canonical: spaces": lambda e: lines(*e[:3]) + json.dumps(e[3], sort_keys=True).encode() + b"\n",
    "not canonical: key order": lambda e: (
        lines(*e[:3])
        + json.dumps(dict(reversed(sorted(e[3].items()))), separators=(",", ":")).encode()
        + b"\n"
    ),
    "not canonical: CRLF": lambda e: lines(*e).replace(b"\n", b"\r\n"),
    "blank line inside": lambda e: lines(*e[:2]) + b"\n" + lines(*e[2:]),
    "blank line at the end": lambda e: lines(*e) + b"\n",
    "not an object": lambda e: lines(*e) + b"[]\n",
}


@pytest.mark.parametrize("tamper", TAMPERS.values(), ids=TAMPERS.keys())
def test_tampered_chain_is_refused(ledger: Ledger, tamper: Callable[[list[Event]], bytes]) -> None:
    ledger.path.write_bytes(tamper(ledger.events()))
    assert_refused(ledger, "ledger_tampered", ValidationError)


# expected_head


def test_later_events_after_expected_head_are_fine(ledger: Ledger) -> None:
    for record in ledger.events():
        ledger.verify(head_of(record))


@pytest.mark.parametrize(
    "change",
    [
        lambda e: lines(*e[:3]),
        lambda e: b"",
        lambda e: lines(*e[:3], reseal(e[3], action="forged")),
    ],
    ids=["last dropped", "all dropped", "last rewritten and resealed"],
)
def test_trailing_change_shows_only_against_expected_head(
    ledger: Ledger, change: Callable[[list[Event]], bytes]
) -> None:
    head = ledger.head()
    ledger.path.write_bytes(change(ledger.events()))
    ledger.verify()  # a hash chain alone cannot show this
    assert_code("ledger_tampered", ValidationError, ledger.verify, head)


@pytest.mark.parametrize(
    "change",
    [{"seq": 1}, {"seq": 0}, {"seq": 5}, {"seq": None}, {"seq": "4"}, {"hash": DIGEST_A}, {"hash": None}],
    ids=str,
)
def test_expected_head_must_match_seq_and_hash(ledger: Ledger, change: Event) -> None:
    head = {**head_of(ledger.events()[-1]), **change}
    assert_code("ledger_tampered", ValidationError, ledger.verify, head)


def test_append_only_on_the_expected_head(ledger: Ledger) -> None:
    old, *_, last = ledger.events()
    first = ledger.append(event(), expected_head=head_of(last))
    before = ledger.path.read_bytes()
    stale = [head_of(last), head_of(old), {**head_of(first), "hash": DIGEST_A}, {**head_of(first), "seq": 1}]
    for head in stale:
        with pytest.raises(PreconditionError) as info:
            ledger.append(event(), expected_head=head)
        assert (info.value.code, info.value.retryable) == ("ledger_moved", True)
    assert ledger.path.read_bytes() == before
    ledger.append(event(), expected_head=ledger.head())


def test_an_expected_head_is_not_found_in_an_empty_ledger(ledger: Ledger, tmp_path: Path) -> None:
    empty = Ledger(tmp_path / "other.jsonl")
    with pytest.raises(PreconditionError) as info:
        empty.append(event(), expected_head=ledger.head())
    assert info.value.code == "ledger_moved"
    assert empty.events() == []


# Interrupted and failed writes


@pytest.mark.parametrize("partial", ["no newline", "half a line", "only a fragment"])
def test_torn_last_line_is_refused_until_truncated(ledger: Ledger, partial: str) -> None:
    whole = ledger.path.read_bytes()
    start_of_last = whole.rindex(b"\n", 0, -1) + 1
    torn = {"no newline": whole[:-1], "half a line": whole[: start_of_last + 40], "only a fragment": b'{"a'}
    ledger.path.write_bytes(torn[partial])
    assert_refused(ledger, "ledger_torn", PreconditionError)

    complete = torn[partial].rfind(b"\n") + 1
    os.truncate(ledger.path, complete)
    assert ledger.append(event())["seq"] == whole[:complete].count(b"\n") + 1
    ledger.verify()


def _fail_after_short_write(real: Callable[..., int]) -> Callable[..., int]:
    calls = iter([True])

    def write(descriptor: int, data: bytes) -> int:
        if next(calls, False):
            return real(descriptor, bytes(data)[:20])
        raise OSError(errno.ENOSPC, "no space")

    return write


def _raise(error: BaseException) -> Callable[..., Any]:
    def fail(*_: Any) -> Any:
        raise error

    return fail


@pytest.mark.parametrize("existing", [0, 4])
@pytest.mark.parametrize(
    ("name", "broken", "raised"),
    [
        ("write", lambda: _fail_after_short_write(os.write), PreconditionError),
        ("fsync", lambda: _raise(OSError(errno.EIO, "io")), PreconditionError),
        ("fsync", lambda: _raise(KeyboardInterrupt()), KeyboardInterrupt),
    ],
    ids=["short write then full disk", "fsync fails", "fsync interrupted"],
)
def test_failed_append_rolls_back(
    ledger: Ledger,
    monkeypatch: pytest.MonkeyPatch,
    existing: int,
    name: str,
    broken: Callable[[], Callable[..., Any]],
    raised: type[BaseException],
) -> None:
    before = lines(*ledger.events()[:existing])
    ledger.path.write_bytes(before)
    with monkeypatch.context() as patch:
        patch.setattr(f"bettong.ledger.os.{name}", broken())
        with pytest.raises(raised) as info:
            ledger.append(event())
    if isinstance(info.value, BettongError):
        assert info.value.code == "write_failed"
    assert ledger.path.read_bytes() == before
    assert ledger.append(event())["seq"] == existing + 1


def test_short_writes_are_completed(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    real = os.write
    with monkeypatch.context() as patch:
        patch.setattr("bettong.ledger.os.write", lambda fd, data: real(fd, bytes(data)[:7]))
        record = ledger.append(event())
    assert ledger.events()[-1] == record


def _append_many(path: Path, start: Any, count: int) -> None:
    start.wait()
    for _ in range(count):
        Ledger(path).append(event(actor={**OPERATOR.to_dict(), "session_id": f"session-{os.getpid()}"}))


def test_concurrent_processes_build_one_chain(tmp_path: Path) -> None:
    path = tmp_path / "ledger.jsonl"
    context = multiprocessing.get_context("spawn")
    start = context.Barrier(4, timeout=30)  # a worker that dies breaks the barrier, not the run
    workers = [context.Process(target=_append_many, args=(path, start, 15)) for _ in range(4)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)
    assert [worker.exitcode for worker in workers] == [0] * 4
    # multiprocessing leaves a helper running, which other tests would take for a worker that Bettong left. The
    # semaphores of the barrier go first, because the helper would remove them too.
    del worker, workers, start
    resource_tracker._resource_tracker._stop()  # type: ignore[attr-defined]
    events = Ledger(path).events()  # verifies the chain
    sessions = [record["actor"]["session_id"] for record in events]
    assert sorted(sessions.count(name) for name in set(sessions)) == [15] * 4


# Refused events and paths


@pytest.mark.parametrize(
    ("fields", "code"),
    [
        *(({name: 1}, "event_field_reserved") for name in ("seq", "id", "at", "prev_hash", "hash")),
        ({"actor": {**OPERATOR.to_dict(), "role": "admin"}}, "schema_invalid"),
        ({"actor": {**OPERATOR.to_dict(), "session_id": ""}}, "schema_invalid"),
        ({"status": "blocked"}, "schema_invalid"),
        ({"status": "failed"}, "schema_invalid"),
        ({"status": "ok", "error": ERROR}, "schema_invalid"),
        ({"status": "done"}, "schema_invalid"),
        ({"inputs": {"contract": "not-a-digest"}}, "schema_invalid"),
        ({"schema": "bettong.ledger-event/2"}, "schema_invalid"),
        ({"note": "x"}, "schema_invalid"),
    ],
    ids=str,
)
def test_bad_event_is_refused(ledger: Ledger, fields: Event, code: str) -> None:
    before = ledger.path.read_bytes()
    assert_code(code, ValidationError, ledger.append, event(**fields))
    assert ledger.path.read_bytes() == before


def test_actor_roles_and_ids() -> None:
    assert set(ROLES) == {"operator", "verifier", "falsifier", "scaffolder"}
    for role in ROLES:
        actor = Actor(role, "a", "s")
        assert actor.to_dict() == {"role": role, "agent_id": "a", "session_id": "s"}
    for bad in (("admin", "a", "s"), ("", "a", "s"), ("operator", "", "s"), ("operator", "a", "")):
        assert_code("actor_invalid", ValidationError, Actor, *bad)


def test_symlinked_ledger_is_refused(ledger: Ledger, tmp_path: Path) -> None:
    for name, target in (("link", ledger.path), ("dangling", tmp_path / "absent")):
        link = Ledger(tmp_path / name)
        link.path.symlink_to(target)
        assert_code("ledger_symlinked", PreconditionError, link.events)
        assert_code("ledger_symlinked", PreconditionError, link.append, event())
    assert len(ledger.events()) == 4
    assert not (tmp_path / "absent").exists()


def test_missing_directory_is_not_an_empty_ledger(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "absent" / "ledger.jsonl")
    assert_code("file_missing", PreconditionError, ledger.events)
    assert_code("file_missing", PreconditionError, ledger.append, event())


def test_platform_without_file_locks_is_refused(ledger: Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bettong.ledger.fcntl", None)
    assert_refused(ledger, "platform_unsupported", PreconditionError)


# RunState


def state(**fields: Any) -> RunState:
    return RunState(**{"investigation": INVESTIGATION, "contract_content_sha256": DIGEST_A, **fields})


def test_new_session_resumes_after_crash(tmp_path: Path) -> None:
    ledger_path, state_path = tmp_path / "ledger.jsonl", tmp_path / "state.json"
    counters = {"total_bytes": 10, "objects": 1, "runtime_seconds": 2, "solver_calls": 3}
    first = Ledger(ledger_path)
    first.append(event())
    saved = state(phase="freeze", digests={"contract": DIGEST_A}, counters=counters, ledger_head=first.head())
    saved.save(state_path)
    first.append(event(phase="acquire", status="blocked", error=ERROR))
    del first, saved  # the crash: the second event is on disk but no checkpoint covers it

    ledger = Ledger(ledger_path)
    resumed = RunState.load(state_path, ledger)
    assert (resumed.investigation, resumed.contract_content_sha256) == (INVESTIGATION, DIGEST_A)
    assert (resumed.phase, resumed.digests, resumed.counters) == ("freeze", {"contract": DIGEST_A}, counters)
    assert resumed.ledger_head == head_of(ledger.events()[0])
    uncovered = [e for e in ledger.events() if e["seq"] > resumed.ledger_head["seq"]]
    assert [(e["phase"], e["status"], e["error"]) for e in uncovered] == [("acquire", "blocked", ERROR)]

    assert ledger.append(event(phase="acquire"))["seq"] == 3
    resumed.phase, resumed.ledger_head = "acquire", ledger.head()
    resumed.save(state_path)
    assert RunState.load(state_path, Ledger(ledger_path)) == resumed


def test_load_refuses_ledger_cut_behind_the_checkpoint(ledger: Ledger, tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    state(ledger_head=ledger.head()).save(path)
    ledger.path.write_bytes(lines(*ledger.events()[:3]))
    assert_code("ledger_tampered", ValidationError, RunState.load, path, ledger)
    ledger.path.unlink()
    assert_code("ledger_tampered", ValidationError, RunState.load, path, ledger)


GOOD_COUNTERS = {"total_bytes": 0, "objects": 0, "runtime_seconds": 0, "solver_calls": 0}


@pytest.mark.parametrize(
    "fields",
    [
        {"counters": {**GOOD_COUNTERS, "objects": -1}},
        {"counters": {**GOOD_COUNTERS, "objects": 1.5}},
        {"counters": {**GOOD_COUNTERS, "objects": True}},
        {"counters": {**GOOD_COUNTERS, "retries": 1}},
        {"counters": {"objects": 1}},
        {"digests": {"contract": "not-a-digest"}},
        {"digests": {"contract": DIGEST_A.upper()}},
        {"contract_content_sha256": ""},
        {"ledger_head": {"seq": 0, "hash": DIGEST_A}},
        {"ledger_head": {"seq": 1}},
    ],
    ids=str,
)
def test_invalid_state_is_neither_saved_nor_loaded(tmp_path: Path, fields: Event) -> None:
    path = tmp_path / "state.json"
    bad = state(**fields)
    assert_code("schema_invalid", ValidationError, bad.save, path)
    assert not path.exists()

    good = state(phase="freeze")
    good.save(path)
    before = path.read_bytes()
    assert_code("schema_invalid", ValidationError, bad.save, path)
    assert path.read_bytes() == before
    assert os.listdir(tmp_path) == ["state.json"]

    path.write_bytes(encode({**json.loads(before), **fields}))
    assert_code("schema_invalid", ValidationError, RunState.load, path)


def test_missing_state_file(tmp_path: Path) -> None:
    assert_code("file_missing", PreconditionError, RunState.load, tmp_path / "state.json")


def test_default_state_has_its_own_zero_counters() -> None:
    first = state()
    first.counters["objects"] = 5
    assert state().counters == GOOD_COUNTERS
