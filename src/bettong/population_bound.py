"""Bind independently approved adapter receipts to a population search before results."""

import hashlib
import os
import re
import stat
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, sync_directory
from bettong.ledger import Actor
from bettong.population import Search, _require, _validate
from bettong.population_run import _run_search, _StageLedger, _write_metadata


def run_bound(
    spec: Search,
    investigation: str,
    operator: Actor,
    destination: Path,
    targets: tuple[Path, Path],
    candidates: tuple[Path, Path],
    *,
    provenance_path: Path,
    evidence: dict[str, Path],
    trusted: str,
) -> str:
    """Return the lifecycle head after committing a receipt-bound search.

    The caller must validate the domain checks and supply the manifest digest
    independently. This binds their exact bytes, without asserting raw acquisition,
    attestation or promotion. Failed attempts retain their exclusive directory.
    """
    _validate(spec)
    _require(operator.role == "operator" and 0 < len(evidence) <= 32)
    _require(all(re.fullmatch("[a-z]{1,32}", name) is not None for name in evidence))
    destination = destination.absolute()
    parent = destination.parent
    _require(parent.resolve(strict=True) == parent and parent.stat().st_uid == os.getuid())
    _require(not parent.stat().st_mode & 0o077)
    contract = digest_of({"schema": "bettong.population/1", **asdict(spec)})
    with ExitStack() as stack:
        held: dict[str, tuple[Path, int, os.stat_result]] = {}
        for name, path in {**evidence, "": provenance_path}.items():
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, descriptor)
            pin = os.fstat(descriptor)
            _require(stat.S_ISREG(pin.st_mode) and pin.st_nlink == 1 and 0 < pin.st_size <= 1048576)
            _require(all(not os.path.samestat(pin, old) for _, _, old in held.values()))
            held[name] = path, descriptor, pin

        def manifest() -> dict[str, Any]:
            hashes = {}
            for name, (path, descriptor, pin) in held.items():
                data = os.pread(descriptor, pin.st_size + 1, 0)
                current = os.fstat(descriptor)
                _require(len(data) == pin.st_size and os.path.samestat(pin, path.lstat()))
                _require(current.st_ctime_ns == pin.st_ctime_ns and current.st_mtime_ns == pin.st_mtime_ns)
                hashes[name] = hashlib.sha256(data).hexdigest()
            _require(hashes.pop("") == spec.provenance)
            value = dict(
                schema="bettong.population-evidence/1",
                investigation=investigation,
                operator=operator.to_dict(),
                contract=contract,
                evidence=hashes,
            )
            _require(digest_of(value) == trusted)
            return value

        raw = canonical_json_bytes(manifest())
        destination.mkdir(mode=0o700)
        sync_directory(parent)
        directory = os.open(destination, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        stack.callback(os.close, directory)
        _write_metadata(directory, "manifest.json", raw)
        fd = os.open(
            "lifecycle.jsonl",
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
        stack.callback(os.close, fd)
        ledger = _StageLedger(destination / "lifecycle.jsonl", fd)
        events: list[dict[str, Any]] = []

        def check() -> None:
            _require(os.path.samestat(os.fstat(directory), destination.lstat()))
            _require(
                destination.resolve(strict=True) == destination and not destination.stat().st_mode & 0o077
            )
            _require(canonical_json_bytes(manifest()) == raw)
            meta = os.open("manifest.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                info = os.fstat(meta)
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not info.st_mode & 0o077)
                _require(os.pread(meta, len(raw) + 1, 0) == raw)
            finally:
                os.close(meta)
            _require(ledger.events() == events)

        def append(action: str, outputs: dict[str, str]) -> None:
            check()
            previous = {"seq": len(events), "hash": events[-1]["hash"]} if events else {}
            event = ledger.append(
                dict(
                    investigation=investigation,
                    actor=operator.to_dict(),
                    phase="population",
                    action=action,
                    status="ok",
                    inputs={"manifest": trusted, "contract": contract},
                    outputs=outputs,
                ),
                expected_head=previous,
            )
            events.append(event)
            check()

        def start(agreement: str) -> None:
            _require(len(events) == 1)
            append("results_started", {"agreement": agreement})

        def commit(candidate: str) -> None:
            _require(len(events) == 2)
            append("candidate", {"head": candidate})

        append("evidence_bound", {"provenance": spec.provenance})
        _run_search(
            spec,
            investigation,
            operator,
            destination / "projection",
            targets,
            candidates,
            provenance_path,
            start,
            check,
            commit,
            evidence_files=tuple(pin for name, (_, _, pin) in held.items() if name),
        )
        _require(len(events) == 3)
        return str(events[-1]["hash"])
