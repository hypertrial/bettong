"""Recount a committed search from externally trusted projections in a fresh session."""

import hashlib
import os
import stat
import tempfile
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Any, BinaryIO

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, sync_directory
from bettong.ledger import Actor, Ledger
from bettong.population import Search, _require, _validate
from bettong.population_reference import recount
from bettong.population_run import _StageLedger


def _recount_held(
    spec: Search, pairs: list, stored: BinaryIO, raw: bytes, stable: Callable[[], None]
) -> dict:
    """Verify complete held streams and independently recount without reopening paths."""
    stable()
    for a, b, pin in pairs:
        a.seek(0)
        b.seek(0)
        digest = hashlib.sha256()
        left = pin.size
        while left:
            chunk = a.read(min(left, 1048576))
            _require(bool(chunk) and chunk == b.read(len(chunk)))
            digest.update(chunk)
            left -= len(chunk)
        _require(not a.read(1) and not b.read(1) and digest.hexdigest() == pin.sha256)
        b.seek(0)
    stable()
    stored.seek(0)
    actual = recount(spec, pairs[0][1], pairs[1][1], stored)
    _require(canonical_json_bytes(actual) == raw)
    for stream, sha in [
        (stored, actual["sha256"]),
        *((x, pin.sha256) for a, b, pin in pairs for x in (a, b)),
    ]:
        stream.seek(0)
        digest = hashlib.sha256()
        while block := stream.read(1048576):
            digest.update(block)
        _require(digest.hexdigest() == sha)
    stable()
    return actual


def _recheck(
    spec: Search,
    root: Path,
    targets: tuple[Path, Path],
    candidates: tuple[Path, Path],
    investigation: str,
    candidate_head: str,
    verifier: Actor,
    destination: Path,
    *,
    expected_operator: Actor | None = None,
    _held: dict | None = None,
    _stable_extra: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Write a separate verification ledger after a complete independent recount.

    Supply the frozen specification and committed head outside the evidence.
    Use private directories. This checks projections, not raw source acquisition.
    File errors and invalid evidence raise OSError or a BettongError.
    """
    _validate(spec)
    _require(verifier.role == "verifier" and len(targets) == len(candidates) == 2)
    _require(not root.is_symlink() and not os.path.lexists(destination))
    contract = {"schema": "bettong.population/1", **asdict(spec)}
    binding = digest_of(contract)
    history = root / "history.jsonl"
    with ExitStack() as stack:
        files: list[tuple[Path, BinaryIO, os.stat_result]] = []

        def hold(path: Path, limit: int) -> BinaryIO:
            file = stack.enter_context(
                open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK))
            )
            info = os.fstat(file.fileno())
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit)
            _require(all(not os.path.samestat(info, old) for _, _, old in files))
            files.append((path, file, info))
            return file

        def stable() -> None:
            if _stable_extra is not None:
                _stable_extra()
            for path, file, old in files:
                info = os.fstat(file.fileno())
                _require(os.path.samestat(info, path.lstat()) and info.st_nlink == 1)
                _require(
                    (old.st_ctime_ns, old.st_mtime_ns, old.st_size)
                    == (info.st_ctime_ns, info.st_mtime_ns, info.st_size)
                )

        _require(hold(root / "contract.json", 8192).read(8193) == canonical_json_bytes(contract))
        raw = hold(root / "result.json", 8192).read(8193)
        result = loads_strict(raw)
        _require(
            isinstance(result, dict)
            and raw == canonical_json_bytes(result)
            and result.get("contract") == binding
        )
        scratch = stack.enter_context(tempfile.TemporaryDirectory(dir=destination.parent))
        held_history = hold(history, 65536)
        chain = held_history.read(65537)
        _require(len(chain) <= 65536)
        snapshot = Path(scratch) / "snapshot.jsonl"
        snapshot.write_bytes(chain)
        events = Ledger(snapshot).events()
        _require(len(events) == 3 and events[-1]["hash"] == candidate_head)
        _require(chain == b"".join(canonical_json_bytes(e) + b"\n" for e in events))
        operator = events[0]["actor"]
        if expected_operator is not None:
            _require(operator == expected_operator.to_dict())
        _require(
            operator["role"] == "operator"
            and operator["agent_id"] != verifier.agent_id
            and operator["session_id"] != verifier.session_id
        )
        expected = (
            ("freeze", {"provenance": spec.provenance}),
            ("agreement", {"agreement": binding}),
            ("candidate", {"candidate": digest_of(result)}),
        )
        for event, (action, outputs) in zip(events, expected, strict=True):
            _require(
                event["investigation"] == investigation
                and event["actor"] == operator
                and event["phase"] == "population"
                and event["status"] == "ok"
                and event.get("error") is None
            )
            _require(
                event["inputs"] == {"contract": binding}
                and event["action"] == action
                and event["outputs"] == outputs
            )

        if _held is None:
            stored = hold(root / "results.jsonl", spec.output_bytes)
            pairs = [
                (hold(a, p.size), hold(b, p.size), p)
                for (a, b), p in ((targets, spec.targets), (candidates, spec.candidates))
            ]
        else:
            stored = _held["results.jsonl"]
            pairs = [
                (_held["target-a.tsv"], _held["target-b.tsv"], spec.targets),
                (_held["candidate-a.tsv"], _held["candidate-b.tsv"], spec.candidates),
            ]
        actual = _recount_held(spec, pairs, stored, raw, stable)
        held_history.seek(0)
        _require(held_history.read(65537) == chain)
        stable()
        path = Path(scratch) / "verification.jsonl"
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        stack.callback(os.close, fd)
        ledger = _StageLedger(path, fd)
        event = ledger.append(
            dict(
                investigation=investigation,
                actor=verifier.to_dict(),
                phase="population",
                action="recount",
                status="ok",
                inputs={"contract": binding, "head": candidate_head, "provenance": spec.provenance},
                outputs={"candidate": digest_of(actual), "results": actual["sha256"]},
                error=None,
            ),
            expected_head={},
        )
        _require(ledger.events() == [event])
        stable()
        info = os.fstat(fd)
        _require(stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)
        _require(os.path.samestat(info, path.lstat()))
        os.link(ledger.path, destination, follow_symlinks=False)
        _require(os.path.samestat(info, destination.lstat()))
        ledger.path.unlink()
        final = os.fstat(fd)
        _require(final.st_nlink == 1 and os.path.samestat(final, destination.lstat()))
        _require(
            stat.S_IMODE(final.st_mode) == 0o600
            and os.pread(fd, 65537, 0) == canonical_json_bytes(event) + b"\n"
        )
        sync_directory(destination.parent)
        stable()
        published = os.fstat(fd)
        _require(os.path.samestat(published, destination.lstat()) and published.st_nlink == 1)
        _require(published.st_ctime_ns == final.st_ctime_ns and stat.S_IMODE(published.st_mode) == 0o600)
        _require(os.pread(fd, 65537, 0) == canonical_json_bytes(event) + b"\n")
        return event


def recheck(
    spec: Search,
    root: Path,
    targets: tuple[Path, Path],
    candidates: tuple[Path, Path],
    investigation: str,
    candidate_head: str,
    verifier: Actor,
    destination: Path,
    *,
    expected_operator: Actor | None = None,
) -> dict[str, Any]:
    """Independently recount and create a verification ledger."""
    return _recheck(
        spec,
        root,
        targets,
        candidates,
        investigation,
        candidate_head,
        verifier,
        destination,
        expected_operator=expected_operator,
    )
