"""Offline replay of population projections, not raw acquisition or source decoding."""

import hashlib
import os
import stat
import tempfile
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Any, BinaryIO

from bettong.canonical import canonical_json_bytes
from bettong.ledger import Actor, Ledger
from bettong.population import Search, _require, _validate
from bettong.population_check import recheck
from bettong.population_transfer import _NAMES

_METADATA = frozenset({"id", "at", "prev_hash", "hash"})


def replay_projection(
    spec: Search,
    root: Path,
    investigation: str,
    candidate_head: str,
    verifier_head: str,
    scratch: Path,
    *,
    expected_operator: Actor | None = None,
) -> dict[str, Any]:
    """Recount a flat projection kit against externally trusted specification and heads.

    This is projection-only replay: it does not verify acquisition or decoding of raw
    sources. The original verifier event is returned; the temporary recount event is
    discarded. The caller must supply a private scratch directory outside the kit.
    """
    _validate(spec)
    _require(not root.is_symlink() and root.is_dir())
    _require(not scratch.is_symlink() and scratch.is_dir())
    real_root = root.resolve(strict=True)
    real_scratch = scratch.resolve(strict=True)
    _require(real_root != real_scratch and real_root not in real_scratch.parents)

    def check_layout() -> None:
        with os.scandir(root) as entries:
            for entry in entries:
                _require(entry.name in _NAMES)

    check_layout()
    limits = {
        "contract.json": 8192,
        "history.jsonl": 65536,
        "result.json": 8192,
        "results.jsonl": spec.output_bytes,
        "target-a.tsv": spec.targets.size,
        "target-b.tsv": spec.targets.size,
        "candidate-a.tsv": spec.candidates.size,
        "candidate-b.tsv": spec.candidates.size,
        "verification.jsonl": 65536,
    }
    with ExitStack() as stack:
        files: dict[str, tuple[BinaryIO, os.stat_result, str]] = {}
        root_info = root.stat()

        def digest(file: BinaryIO, size: int) -> str:
            file.seek(0)
            sha = hashlib.sha256()
            remaining = size
            while remaining:
                block = file.read(min(remaining, 1048576))
                _require(bool(block))
                sha.update(block)
                remaining -= len(block)
            _require(not file.read(1))
            return sha.hexdigest()

        for name in sorted(_NAMES):
            path = root / name
            file = stack.enter_context(
                open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK))
            )
            info = os.fstat(file.fileno())
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limits[name])
            _require(all(not os.path.samestat(info, old) for _, old, _ in files.values()))
            _require(os.path.samestat(info, path.lstat()))
            files[name] = (file, info, digest(file, info.st_size))

        def stable() -> None:
            current_root = root.lstat()
            _require(stat.S_ISDIR(current_root.st_mode) and os.path.samestat(root_info, current_root))
            _require(
                (root_info.st_ctime_ns, root_info.st_mtime_ns)
                == (current_root.st_ctime_ns, current_root.st_mtime_ns)
            )
            check_layout()
            for file, old, expected in files.values():
                _require(digest(file, old.st_size) == expected)
            for name, (file, old, _) in files.items():
                info = os.fstat(file.fileno())
                _require(os.path.samestat(info, (root / name).lstat()) and info.st_nlink == 1)
                _require(
                    (old.st_ctime_ns, old.st_mtime_ns, old.st_size)
                    == (info.st_ctime_ns, info.st_mtime_ns, info.st_size)
                )
            _require(root.lstat().st_ctime_ns == root_info.st_ctime_ns)

        with tempfile.TemporaryDirectory(dir=real_scratch, prefix="population-replay-") as temp:
            work = Path(temp)
            verification, _, _ = files["verification.jsonl"]
            verification.seek(0)
            ledger_bytes = verification.read(65537)
            snapshot = work / "original.jsonl"
            snapshot.write_bytes(ledger_bytes)
            events = Ledger(snapshot).events()
            _require(len(events) == 1 and events[0]["hash"] == verifier_head)
            event = events[0]
            _require(ledger_bytes == canonical_json_bytes(event) + b"\n")
            actor = event["actor"]
            verifier = Actor(actor["role"], actor["agent_id"], actor["session_id"])
            stable()
            reconstructed = recheck(
                spec,
                root,
                (root / "target-a.tsv", root / "target-b.tsv"),
                (root / "candidate-a.tsv", root / "candidate-b.tsv"),
                investigation,
                candidate_head,
                verifier,
                work / "recount.jsonl",
                expected_operator=expected_operator,
            )
            _require(
                {k: v for k, v in event.items() if k not in _METADATA}
                == {k: v for k, v in reconstructed.items() if k not in _METADATA}
            )
            stable()
            return event


def replay_reviewed(
    spec: Search,
    root: Path,
    investigation: str,
    candidate_head: str,
    verifier_head: str,
    scratch: Path,
    *,
    operator: Actor,
    verifier: Actor,
    reviewer: Actor,
    review: bytes,
    review_digest: str,
    evidence: Mapping[str, bytes],
) -> dict[str, Any]:
    """Recount projections and validate an externally authorized review of the same candidate.

    The three identities and trusted hashes come from the caller's independent records.
    This verifies the recorded judgment, not the underlying raw acquisition or decoding.
    It confers no publication authority. Invalid evidence raises a BettongError.
    """
    from bettong.population_review import check_review

    checked = check_review(
        review,
        review_digest,
        spec=spec,
        investigation=investigation,
        candidate_head=candidate_head,
        operator=operator,
        verifier=verifier,
        reviewer=reviewer,
        evidence=evidence,
    )
    event = replay_projection(
        spec, root, investigation, candidate_head, verifier_head, scratch, expected_operator=operator
    )
    _require(event["actor"] == verifier.to_dict())
    return {
        "schema": "bettong.population.reviewed-replay/1",
        "investigation": investigation,
        "contract": event["inputs"]["contract"],
        "candidate_head": candidate_head,
        "verifier_head": verifier_head,
        "review": checked,
        "results": event["outputs"]["results"],
        "raw_recomputed": False,
    }


def replay_pinned(
    root: Path,
    investigation: str,
    contract_digest: str,
    candidate_head: str,
    verifier_head: str,
    scratch: Path,
) -> dict[str, Any]:
    """Recover the frozen search only from externally authenticated canonical bytes."""
    from bettong.canonical import loads_strict
    from bettong.population import Projection
    from bettong.stream_transfer import _directory

    _directory(root)
    _directory(scratch)
    with open(
        root / "contract.json", "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)
    ) as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 8192)
        raw = stream.read(8193)
    _require(len(raw) <= 8192 and hashlib.sha256(raw).hexdigest() == contract_digest)
    record = loads_strict(raw)
    _require(isinstance(record, dict) and record.get("schema") == "bettong.population/1")
    _require(canonical_json_bytes(record) == raw and isinstance(record.get("shifts"), list))
    try:
        spec = Search(
            record["provenance"],
            Projection(**record["targets"]),
            Projection(**record["candidates"]),
            record["fields"],
            tuple(record["shifts"]),
            record["output_bytes"],
        )
    except (TypeError, KeyError):
        _require(False)
        raise AssertionError("unreachable") from None
    _require(canonical_json_bytes({"schema": "bettong.population/1", **asdict(spec)}) == raw)
    return replay_projection(spec, root, investigation, candidate_head, verifier_head, scratch)
