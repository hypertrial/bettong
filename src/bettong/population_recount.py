"""Independent recount of a receipt-bound population search."""

import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, sync_directory
from bettong.ledger import Actor, Ledger
from bettong.population import Search, _require, _validate
from bettong.population_check import recheck
from bettong.population_run import _StageLedger


def recheck_bound(
    spec: Search,
    root: Path,
    targets: tuple[Path, Path],
    candidates: tuple[Path, Path],
    investigation: str,
    candidate_head: str,
    verifier: Actor,
    destination: Path,
    *,
    operator: Actor,
    lifecycle_head: str,
    trusted: str,
    evidence: dict[str, Path],
    provenance_path: Path,
) -> dict[str, Any]:
    """Recount projections and bind the independently supplied lifecycle and evidence pins.

    This is not a raw-source check or promotion. Invalid evidence raises a
    BettongError; filesystem failures raise OSError. A failed write may remain.
    """
    _validate(spec)
    _require(operator.role == "operator" and verifier.role == "verifier")
    _require(0 < len(evidence) <= 32 and all(re.fullmatch(r"[a-z]{1,32}", n) for n in evidence))
    _require(not os.path.lexists(destination) and not root.is_symlink())
    contract = digest_of({"schema": "bettong.population/1", **asdict(spec)})
    with ExitStack() as stack:
        held: list[tuple[Path, int, os.stat_result, bytes | None]] = []

        def hold(path: Path, limit: int, *, metadata_only: bool = False) -> bytes:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit)
            _require(metadata_only or info.st_size > 0)
            _require(all(not os.path.samestat(info, old) for _, _, old, _ in held))
            raw = None if metadata_only else os.pread(fd, limit + 1, 0)
            _require(raw is None or len(raw) == info.st_size)
            held.append((path, fd, info, raw))
            return raw if raw is not None else b""

        def stable() -> None:
            for path, fd, old, raw in held:
                info = os.fstat(fd)
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                _require(os.path.samestat(info, path.lstat()))
                _require(
                    (old.st_ctime_ns, old.st_mtime_ns, old.st_size)
                    == (info.st_ctime_ns, info.st_mtime_ns, info.st_size)
                )
                if raw is not None:
                    _require(os.pread(fd, len(raw) + 1, 0) == raw)

        hashes = {name: hashlib.sha256(hold(path, 1048576)).hexdigest() for name, path in evidence.items()}
        _require(hashlib.sha256(hold(provenance_path, 1048576)).hexdigest() == spec.provenance)
        manifest = dict(
            schema="bettong.population-evidence/1",
            investigation=investigation,
            operator=operator.to_dict(),
            contract=contract,
            evidence=hashes,
        )
        _require(digest_of(manifest) == trusted)
        _require(hold(root / "manifest.json", 1048576) == canonical_json_bytes(manifest))
        outer = hold(root / "lifecycle.jsonl", 65536)
        projection = hold(root / "projection" / "history.jsonl", 65536)
        hold(root / "projection" / "contract.json", 8192)
        hold(root / "projection" / "result.json", 8192)
        hold(root / "projection" / "results.jsonl", spec.output_bytes, metadata_only=True)
        for path, limit in (
            *[(p, spec.targets.size) for p in targets],
            *[(p, spec.candidates.size) for p in candidates],
        ):
            hold(path, limit, metadata_only=True)
        scratch = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=destination.parent)))

        def chain(data: bytes, name: str) -> list[dict[str, Any]]:
            path = scratch / name
            path.write_bytes(data)
            result = Ledger(path).events()
            _require(data == b"".join(canonical_json_bytes(e) + b"\n" for e in result))
            return result

        events = chain(outer, "outer")
        inner = chain(projection, "inner")
        _require(len(events) == len(inner) == 3 and events[-1]["hash"] == lifecycle_head)
        _require(inner[-1]["hash"] == candidate_head)
        expected = (
            ("evidence_bound", {"provenance": spec.provenance}),
            ("results_started", {"agreement": inner[1]["hash"]}),
            ("candidate", {"head": candidate_head}),
        )
        for event, (action, outputs) in zip(events, expected, strict=True):
            _require(event["investigation"] == investigation and event["actor"] == operator.to_dict())
            _require(event["phase"] == "population" and event["action"] == action and event["status"] == "ok")
            _require(
                event["error"] is None and event["inputs"] == {"manifest": trusted, "contract": contract}
            )
            _require(event["outputs"] == outputs)
        stable()
        receipt = recheck(
            spec,
            root / "projection",
            targets,
            candidates,
            investigation,
            candidate_head,
            verifier,
            scratch / "recount.jsonl",
            expected_operator=operator,
        )
        stable()
        fd = os.open(destination, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW, 0o600)
        stack.callback(os.close, fd)
        ledger = _StageLedger(destination, fd)
        event = ledger.append(
            dict(
                investigation=investigation,
                actor=verifier.to_dict(),
                phase="population",
                action="bound_recount",
                status="ok",
                inputs={
                    "contract": contract,
                    "candidate_head": candidate_head,
                    "lifecycle_head": lifecycle_head,
                    "manifest": trusted,
                },
                outputs=receipt["outputs"],
                error=None,
            ),
            expected_head={},
        )
        _require(ledger.events() == [event] and stat.S_IMODE(os.fstat(fd).st_mode) == 0o600)
        stable()
        sync_directory(destination.parent)
        stable()
        final = os.fstat(fd)
        _require(stat.S_ISREG(final.st_mode) and final.st_nlink == 1 and stat.S_IMODE(final.st_mode) == 0o600)
        _require(os.path.samestat(final, destination.lstat()))
        _require(os.pread(fd, 65537, 0) == canonical_json_bytes(event) + b"\n")
        _require(ledger.events() == [event])
        stable()
        return event


def replay_bound(
    spec: Search,
    root: Path,
    targets: tuple[Path, Path],
    candidates: tuple[Path, Path],
    investigation: str,
    candidate_head: str,
    verifier: Actor,
    destination: Path,
    *,
    operator: Actor,
    lifecycle_head: str,
    trusted: str,
    evidence: dict[str, Path],
    provenance_path: Path,
    scratch: Path,
    verifier_head: str,
) -> dict[str, Any]:
    """Recount again and return the original, externally pinned verification event."""
    fd = os.open(destination, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 65536)
        raw = os.pread(fd, 65537, 0)
        _require(len(raw) == info.st_size and os.path.samestat(info, destination.lstat()))
        with tempfile.TemporaryDirectory(prefix=".bound-replay-", dir=scratch) as work:
            workspace = Path(work)
            snapshot = workspace / "original.jsonl"
            snapshot.write_bytes(raw)
            original = Ledger(snapshot).events()
            _require(len(original) == 1 and original[0]["hash"] == verifier_head)
            _require(raw == canonical_json_bytes(original[0]) + b"\n")
            fresh = recheck_bound(
                spec,
                root,
                targets,
                candidates,
                investigation,
                candidate_head,
                verifier,
                workspace / "fresh.jsonl",
                operator=operator,
                lifecycle_head=lifecycle_head,
                trusted=trusted,
                evidence=evidence,
                provenance_path=provenance_path,
            )
            for key in ("investigation", "actor", "phase", "action", "status", "inputs", "outputs", "error"):
                _require(original[0][key] == fresh[key])
            now = os.fstat(fd)
            _require(os.path.samestat(now, destination.lstat()) and now.st_nlink == 1)
            _require(
                (now.st_ctime_ns, now.st_mtime_ns, now.st_size)
                == (info.st_ctime_ns, info.st_mtime_ns, info.st_size)
                and os.pread(fd, 65537, 0) == raw
            )
            return original[0]
    finally:
        os.close(fd)


def replay_review_bound(
    spec: Search,
    root: Path,
    targets: tuple[Path, Path],
    candidates: tuple[Path, Path],
    investigation: str,
    candidate_head: str,
    verifier: Actor,
    destination: Path,
    *,
    operator: Actor,
    lifecycle_head: str,
    trusted: str,
    evidence: dict[str, Path],
    provenance_path: Path,
    scratch: Path,
    verifier_head: str,
    reviewer: Actor,
    review: bytes,
    review_digest: str,
    review_evidence: Mapping[str, bytes],
) -> dict[str, Any]:
    """Recount the exact verification and lifecycle named in an independent review.

    Obtain the review/2 digest from the reviewer outside the evidence directory.
    The review includes the complete review/1 judgment under its own outer pin.
    Caller-owned source checks and authorization of the participants remain external.
    Raises BettongError on invalid evidence and OSError on filesystem errors.
    """
    from bettong.population_review import _json, check_review

    _require(type(review) is bytes and 0 < len(review) <= 65536)
    _require(type(review_digest) is str and hashlib.sha256(review).hexdigest() == review_digest)
    _require(all(type(actor) is Actor for actor in (operator, verifier, reviewer)))
    _require(
        all(
            type(pin) is str and re.fullmatch("[0-9a-f]{64}", pin)
            for pin in (candidate_head, lifecycle_head, verifier_head, trusted)
        )
    )
    document = _json(review)
    _require(type(document) is dict and type(document.get("review")) is dict)
    judgment = document["review"]
    _require(
        document
        == {
            "schema": "bettong.population.review/2",
            "review": judgment,
            "operator": operator.to_dict(),
            "verifier": verifier.to_dict(),
            "lifecycle_head": lifecycle_head,
            "verifier_head": verifier_head,
            "manifest": trusted,
        }
    )
    inner = canonical_json_bytes(judgment)
    inner_digest = hashlib.sha256(inner).hexdigest()

    def check_judgment() -> None:
        check_review(
            inner,
            inner_digest,
            spec=spec,
            investigation=investigation,
            candidate_head=candidate_head,
            operator=operator,
            verifier=verifier,
            reviewer=reviewer,
            evidence=review_evidence,
        )

    check_judgment()
    event = replay_bound(
        spec,
        root,
        targets,
        candidates,
        investigation,
        candidate_head,
        verifier,
        destination,
        operator=operator,
        lifecycle_head=lifecycle_head,
        trusted=trusted,
        evidence=evidence,
        provenance_path=provenance_path,
        scratch=scratch,
        verifier_head=verifier_head,
    )
    _require(event["hash"] == verifier_head and event["actor"] == verifier.to_dict())
    _require(
        event["inputs"]
        == {
            "candidate_head": candidate_head,
            "lifecycle_head": lifecycle_head,
            "manifest": trusted,
            "contract": judgment["contract"],
        }
    )
    check_judgment()
    return {
        "schema": "bettong.population.reviewed-bound-replay/1",
        "investigation": investigation,
        "contract": event["inputs"]["contract"],
        "candidate_head": candidate_head,
        "lifecycle_head": lifecycle_head,
        "manifest": trusted,
        "verifier_head": event["hash"],
        "review": review_digest,
        "results": event["outputs"]["results"],
        "raw_recomputed": False,
    }
