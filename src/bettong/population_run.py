"""Durably commit a population search over independently supplied projections."""

import fcntl
import hashlib
import os
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, BinaryIO

from bettong.canonical import canonical_json_bytes, digest_of, sync_directory
from bettong.ledger import Actor, Ledger
from bettong.population import Search, _require, _validate, search
from bettong.stream_transfer import _publish


class _StageLedger(Ledger):
    """Lock and append through the original, exclusive staging file only."""

    _byte_limit = 65536

    def __init__(self, path: Path, descriptor: int) -> None:
        super().__init__(path)
        self._fd = descriptor

    def _check(self) -> None:
        info = os.fstat(self._fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= self._byte_limit)
        _require(os.path.samestat(info, self.path.lstat()))

    @contextmanager
    def _locked(self, *, write: bool) -> Iterator[int]:
        self._check()
        fcntl.flock(self._fd, fcntl.LOCK_NB | (fcntl.LOCK_EX if write else fcntl.LOCK_SH))
        try:
            self._check()
            os.lseek(self._fd, 0, os.SEEK_SET)
            yield self._fd
            self._check()
        finally:
            fcntl.flock(self._fd, fcntl.LOCK_UN)


def _write_metadata(stage_fd: int, name: str, data: bytes) -> None:
    """Create one private file inside the unpublished stage."""
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=stage_fd)
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(fd)
    os.fsync(stage_fd)


def run_search(
    spec: Search,
    investigation: str,
    operator: Actor,
    destination: Path,
    targets: tuple[Path, Path],
    candidates: tuple[Path, Path],
    *,
    provenance_path: Path | None = None,
) -> str:
    """Commit a projection search and return its candidate ledger hash.

    This checks the supplied projections, not raw acquisition or promotion.
    Invalid inputs raise a BettongError; filesystem failures raise OSError.
    Supply provenance_path to authenticate a receipt of at most 1 MiB against
    spec.provenance throughout the run. Without it only the digest is bound.
    A failed attempt can leave a private stage or an unconfirmed destination.
    """
    return _run_search(
        spec, investigation, operator, destination, targets, candidates, provenance_path, None, None, None
    )


def _run_search(
    spec: Search,
    investigation: str,
    operator: Actor,
    destination: Path,
    targets: tuple[Path, Path],
    candidates: tuple[Path, Path],
    provenance_path: Path | None,
    start_results: Callable[[str], None] | None,
    check_evidence: Callable[[], None] | None,
    commit_candidate: Callable[[str], None] | None,
    *,
    evidence_files: tuple[os.stat_result, ...] = (),
) -> str:
    _validate(spec)
    _require(operator.role == "operator" and isinstance(investigation, str) and bool(investigation))
    _require(len(targets) == len(candidates) == 2 and not os.path.lexists(destination))
    destination = destination.absolute()
    parent = destination.parent
    _require(
        parent.resolve(strict=True) == parent
        and parent.stat().st_uid == os.getuid()
        and not parent.stat().st_mode & 0o077
    )
    _require(not parent.is_symlink() and parent.is_dir())
    parent_info = parent.stat()
    stage = Path(tempfile.mkdtemp(prefix=f".{destination.name}.stage-", dir=parent))
    stage_info = stage.lstat()
    contract = {"schema": "bettong.population/1", **asdict(spec)}
    binding = digest_of(contract)
    events: list[dict[str, Any]] = []
    head: dict[str, Any] = {}
    history_info: os.stat_result | None = None

    with ExitStack() as stack:
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        parent_fd = os.open(parent, flags)
        stack.callback(os.close, parent_fd)
        stage_fd = os.open(stage.name, flags, dir_fd=parent_fd)
        stack.callback(os.close, stage_fd)
        _require(
            os.path.samestat(parent_info, os.fstat(parent_fd))
            and os.path.samestat(stage_info, os.fstat(stage_fd))
        )
        ledger_fd = os.open(
            "history.jsonl",
            os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_APPEND | os.O_NOFOLLOW,
            0o600,
            dir_fd=stage_fd,
        )
        stack.callback(os.close, ledger_fd)
        ledger = _StageLedger(stage / "history.jsonl", ledger_fd)
        files: list[tuple[Path, BinaryIO, os.stat_result]] = []

        def hold(path: Path, limit: int) -> BinaryIO:
            stream = stack.enter_context(
                open(path, "rb", opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK))
            )
            info = os.fstat(stream.fileno())
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= limit)
            if path.parent == stage:
                _require(stat.S_IMODE(info.st_mode) == 0o600)
            _require(all(not os.path.samestat(info, old) for _, _, old in files))
            _require(all(not os.path.samestat(info, old) for old in evidence_files))
            files.append((path, stream, info))
            return stream

        receipt = hold(provenance_path, 1048576) if provenance_path is not None else None

        def check_receipt() -> None:
            if receipt is not None:
                receipt.seek(0)
                data = receipt.read(1048577)
                _require(0 < len(data) <= 1048576 and hashlib.sha256(data).hexdigest() == spec.provenance)

        def stable() -> None:
            check_receipt()
            _require(os.path.samestat(parent_info, parent.stat()) and not parent.is_symlink())
            _require(os.path.samestat(stage_info, stage.lstat()) and stat.S_ISDIR(stage.lstat().st_mode))
            for path, stream, old in files:
                info = os.fstat(stream.fileno())
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
                _require(os.path.samestat(info, path.lstat()))
                _require(
                    (info.st_ctime_ns, info.st_mtime_ns, info.st_size)
                    == (old.st_ctime_ns, old.st_mtime_ns, old.st_size)
                )

        def check_ledger() -> None:
            with open(
                stage / "history.jsonl",
                "rb",
                opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK),
            ) as src:
                info = os.fstat(src.fileno())
                _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 65536)
                raw = src.read(65537)
                _require(os.path.samestat(info, (stage / "history.jsonl").lstat()))
            _require(raw == b"".join(canonical_json_bytes(event) + b"\n" for event in events))

        def record(action: str, outputs: dict[str, str]) -> None:
            nonlocal head, history_info
            stable()
            if history_info is not None:
                current = (stage / "history.jsonl").lstat()
                _require(stat.S_ISREG(current.st_mode) and current.st_nlink == 1)
                _require(os.path.samestat(history_info, current))
                _require(
                    (history_info.st_ctime_ns, history_info.st_mtime_ns, history_info.st_size)
                    == (current.st_ctime_ns, current.st_mtime_ns, current.st_size)
                )
            if events:
                check_ledger()
            event = ledger.append(
                {
                    "investigation": investigation,
                    "actor": operator.to_dict(),
                    "phase": "population",
                    "action": action,
                    "status": "ok",
                    "inputs": {"contract": binding},
                    "outputs": outputs,
                    "error": None,
                },
                expected_head=head,
            )
            current = (stage / "history.jsonl").lstat()
            _require(stat.S_ISREG(current.st_mode) and current.st_nlink == 1)
            _require(history_info is None or os.path.samestat(history_info, current))
            history_info = current
            events.append(event)
            head = {"seq": event["seq"], "hash": event["hash"]}
            stable()
            check_ledger()

        _write_metadata(stage_fd, "contract.json", canonical_json_bytes(contract))
        contract_file = hold(stage / "contract.json", 8192)
        _require(contract_file.read(8193) == canonical_json_bytes(contract))
        target_streams = (hold(targets[0], spec.targets.size), hold(targets[1], spec.targets.size))
        candidate_streams = (
            hold(candidates[0], spec.candidates.size),
            hold(candidates[1], spec.candidates.size),
        )
        record("freeze", {"provenance": spec.provenance})

        def agreement(actual: str) -> None:
            info = os.fstat(sink.fileno())
            _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            _require(os.path.samestat(info, (stage / "results.jsonl").lstat()))
            _require(actual == binding)
            record("agreement", {"agreement": binding})
            if start_results is not None:
                start_results(head["hash"])
                stable()
                check_ledger()

        result_fd = os.open(
            "results.jsonl", os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=stage_fd
        )
        with os.fdopen(result_fd, "w+b") as sink:
            result = search(spec, target_streams, candidate_streams, agreement, sink)
            stable()
            sink_info = os.fstat(sink.fileno())
            _require(stat.S_ISREG(sink_info.st_mode) and sink_info.st_nlink == 1)
            _require(os.path.samestat(sink_info, (stage / "results.jsonl").lstat()))
            os.fsync(sink.fileno())
            _require(result["contract"] == binding)
            sink.seek(0)
            _require(hashlib.file_digest(sink, "sha256").hexdigest() == result["sha256"])
            _require(sink.tell() == result["size"])
        results_file = hold(stage / "results.jsonl", spec.output_bytes)
        _require(os.path.samestat(sink_info, os.fstat(results_file.fileno())))
        digest = hashlib.sha256()
        while block := results_file.read(1048576):
            digest.update(block)
        _require(digest.hexdigest() == result["sha256"] and results_file.tell() == result["size"])
        _write_metadata(stage_fd, "result.json", canonical_json_bytes(result))
        result_file = hold(stage / "result.json", 8192)
        _require(result_file.read(8193) == canonical_json_bytes(result))
        if check_evidence is not None:
            check_evidence()
        record("candidate", {"candidate": digest_of(result)})
        _require(len(events) == 3 and [e["action"] for e in events] == ["freeze", "agreement", "candidate"])
        history = hold(stage / "history.jsonl", 65536)
        _require(history.read(65537) == b"".join(canonical_json_bytes(e) + b"\n" for e in events))
        stable()
        check_ledger()
        sync_directory(stage)
        stable()
        check_ledger()
        os.fsync(stage_fd)
        _require(os.path.samestat(stage_info, os.stat(stage.name, dir_fd=parent_fd, follow_symlinks=False)))
        _publish(stage, destination, parent_fd=parent_fd)
        os.fsync(parent_fd)

        def published() -> None:
            _require(os.path.samestat(parent_info, parent.lstat()) and parent.resolve(strict=True) == parent)
            _require(
                os.path.samestat(
                    stage_info, os.stat(destination.name, dir_fd=parent_fd, follow_symlinks=False)
                )
            )
            _require(os.path.samestat(stage_info, destination.lstat()))
            _require(
                set(os.listdir(stage_fd))
                == {"contract.json", "history.jsonl", "result.json", "results.jsonl"}
            )
            check_receipt()
            for path, stream, old in files:
                actual = destination / path.name if path.parent == stage else path
                info = os.fstat(stream.fileno())
                _require(os.path.samestat(info, actual.lstat()) and info.st_nlink == 1)
                _require(
                    (old.st_ctime_ns, old.st_mtime_ns, old.st_size)
                    == (info.st_ctime_ns, info.st_mtime_ns, info.st_size)
                )
            history.seek(0)
            _require(history.read(65537) == b"".join(canonical_json_bytes(e) + b"\n" for e in events))

        published()
        if commit_candidate is not None:
            commit_candidate(head["hash"])
            published()
        return str(head["hash"])
