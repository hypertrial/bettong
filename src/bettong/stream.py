"""Internal ordered Parquet part operations for proof-bearing installations.

One pinned source per table and part. Physical byte inventories belong to the
reader receipts. Only logical content and source bindings enter the part digest.
This component does not append ledger events or authorize promotion.
"""

import hashlib
import os
import re
import stat
import subprocess
import tempfile
import time
from collections.abc import Mapping
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, sync_directory
from bettong.engine import Engine, _read, installed_engine, installed_proof
from bettong.errors import PreconditionError, ValidationError
from bettong.leanbridge import kill_group
from bettong.privacy import private_directory

_TABLES = {"frame", "hourly", "daily"}
_CLAIMS = ("daily-max", "daily-mean")
_REASONS = {
    "no_records",
    "missing_key",
    "repeated_key",
    "unexpected_records",
    "missing_value",
    "unlisted_code",
    "nothing_selected",
}
_LIMIT = 200_000_000_000


def _require(value: object) -> None:
    if not value:
        raise ValidationError(
            "Streaming agreement or evidence validation failed.",
            code="stream_mismatch",
            next_action="Check the part, independent reader receipts and installed engine.",
        )


def _hash(value: object) -> bool:
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value) is not None


def _hashes(value: Any, names: set[str]) -> bool:
    return type(value) is dict and value.keys() == names and all(map(_hash, value.values()))


def _segment(key: str) -> bool:
    return (
        type(key) is str and key not in (".", "..") and re.fullmatch("[A-Za-z0-9_.-]{1,128}", key) is not None
    )


@dataclass(frozen=True)
class Part:
    plan: str
    part: str
    profile: str
    units: int
    rows: int
    first: str
    last: str
    daily: str
    hourly: str

    def fields(self) -> dict[str, Any]:
        _require(all(_hash(v) for v in (self.plan, self.daily, self.hourly)))
        _require(_segment(self.part))
        for key in (self.first, self.last):
            _require(
                type(key) is str
                and len(key) <= 128
                and key.count("/") <= 1
                and all(_segment(s) for s in key.split("/"))
            )
        _require(type(self.units) is int and 0 < self.units < 2**63)
        _require(type(self.rows) is int and 0 <= self.rows < 2**64)
        _require(self.profile in ("hourly", "series"))
        _require(self.first == self.last if self.units == 1 else self.first < self.last)
        body = asdict(self)
        body["sources"] = {name: body.pop(name) for name in ("daily", "hourly")}
        return body


def _private(path: Path) -> None:
    private_directory(path)
    _require(path.stat().st_uid == os.getuid() and path == path.resolve(strict=True))


def _digest(path: Path, maximum: int) -> str:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
        before = os.fstat(handle.fileno())
        _require(stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_uid == os.getuid())
        _require(0 < before.st_size <= maximum)
        result = hashlib.file_digest(handle, "sha256").hexdigest()
        after = path.lstat()
        _require(os.path.samestat(before, after) and before.st_ctime_ns == after.st_ctime_ns)
        return result


@dataclass(frozen=True)
class ReaderOutput:
    directory: Path
    sources: dict[str, str]

    def inventory(self, part: Part) -> dict[str, str]:
        _private(self.directory)
        _require(self.sources == part.fields()["sources"])
        _require({x.name for x in self.directory.iterdir()} == {f"{table}.parquet" for table in _TABLES})
        return {name: _digest(self.directory / f"{name}.parquet", _LIMIT - 1) for name in _TABLES}


def _counts(counts: Any, units: int) -> None:
    _require(type(counts) is dict)
    totals = dict.fromkeys(_CLAIMS, 0)
    decisive = dict.fromkeys(_CLAIMS, 0)
    for key, n in counts.items():
        _require(type(n) is int and 0 < n <= units)
        fields = key.split("/")
        if len(fields) == 2 and fields[0] in totals and fields[1] == "decided_with_gaps":
            continue
        _require(len(fields) == 3 and fields[0] in totals)
        claim, verdict, reason = fields
        _require(
            (verdict in ("SAT", "UNSAT") and not reason)
            or (verdict in ("UNAVAILABLE", "UNKNOWN") and reason in _REASONS)
        )
        totals[claim] += n
        if verdict in ("SAT", "UNSAT"):
            decisive[claim] += n
    for claim in _CLAIMS:
        _require(counts.get(f"{claim}/decided_with_gaps", 0) <= decisive[claim])
    _require(all(n == units for n in totals.values()))


def _agreement(part: Part, roots: Any, largest: Any) -> dict[str, Any]:
    _require(_hashes(roots, _TABLES))
    _require(type(largest) is int and 0 <= largest <= part.rows <= largest * part.units)
    return {
        "schema": "bettong.agreement/1",
        **part.fields(),
        "roots": roots,
        "pairs": 2 * part.units,
        "largest": largest,
    }


def _bound_agreement(part: Part, agreement: Mapping[str, Any]) -> None:
    body = _agreement(part, agreement.get("roots"), agreement.get("largest"))
    _require(canonical_json_bytes(agreement) == canonical_json_bytes({**body, "digest": digest_of(body)}))


def _validate(
    reply: Any, part: Part, request: bytes, comparing: bool, decisions: Path, compression: int | None = None
) -> dict[str, Any]:
    _require(
        type(reply) is dict
        and reply.keys()
        == {
            "schema",
            "request_sha256",
            "plan",
            "roots",
            "units",
            "rows",
            "pairs",
            "largest",
            "decisions",
            "decision_sha256",
            "counts",
        }
    )
    _require(reply["schema"] == "bettong.stream-reply/1" and reply["plan"] == part.plan)
    _require(reply["request_sha256"] == hashlib.sha256(request).hexdigest())
    for key, n in (("units", part.units), ("rows", part.rows), ("pairs", 2 * part.units)):
        _require(type(reply[key]) is int and reply[key] == n)
    body = _agreement(part, reply["roots"], reply["largest"])
    if comparing:
        _require(reply["counts"] == {} and reply["decisions"] is None and reply["decision_sha256"] is None)
    else:
        _counts(reply["counts"], part.units)
        _require(_hash(reply["decisions"]))
        _require(_hash(reply["decision_sha256"]))
        if compression is None:
            _require(reply["decision_sha256"] == _digest(decisions, min(_LIMIT - 1, part.units * 2048)))
        body.update(
            schema="bettong.stream-result/1",
            decisions=reply["decisions"],
            decision_sha256=reply["decision_sha256"],
            counts=reply["counts"],
        )
    result = {**body, "digest": digest_of(body)}
    if not comparing and compression is not None:
        maximum = min(_LIMIT - 1, part.units * 2048)
        physical = _digest(decisions, maximum)
        # The engine writes exactly one frame and checks its boundary on replay.
        # Independently hash the bounded logical bytes before admitting a new file.
        if loads_strict(request)["operation"] == "decide":
            import pyarrow as pa

            digest = hashlib.sha256()
            total = 0
            with pa.input_stream(str(decisions), compression="zstd") as src:
                while data := src.read(min((1 << 20), maximum + 1 - total)):
                    total += len(data)
                    _require(total <= maximum)
                    digest.update(data)
            _require(total > 0 and digest.hexdigest() == reply["decision_sha256"])
        result["artifact"] = {
            "encoding": "zstd",
            "level": compression,
            "sha256": physical,
            "bytes": decisions.stat().st_size,
        }
    return result


def _run(engine: Engine, folder: Path, data: bytes, deadline: float) -> Any:
    source = folder / "request.json"
    output = folder / "response.json"
    with source.open("xb") as handle:
        handle.write(data)
    _require(len(data) <= 65536 and engine == installed_engine())
    _require(time.monotonic() < deadline)
    with subprocess.Popen(
        [engine.path, source, output],
        cwd=folder,
        env={},
        start_new_session=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as child:
        try:
            status = child.wait(timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            kill_group(child.pid)
            raise
    _require(status == 0 and installed_engine() == engine)
    _require(source.lstat().st_nlink == output.lstat().st_nlink == 1 and _read(source, 65536) == data)
    return loads_strict(_read(output, 65536))


def inspect_primary(
    engine: Engine, part: Part, primary: ReaderOutput, work: Path, *, deadline: float
) -> tuple[dict[str, str], int]:
    """Read a primary part through EOF without producing decisions or agreement evidence."""
    _require(0 < deadline - time.monotonic() <= 3600)
    _private(work)
    _require(not any(work.iterdir()))
    proof = installed_proof(engine)
    before = primary.inventory(part)
    request = canonical_json_bytes(
        {
            "schema": "bettong.stream/1",
            "operation": "inspect",
            **part.fields(),
            "primary": str(primary.directory),
            "second": None,
            "roots": None,
        }
    )
    try:
        reply = _run(engine, work, request, deadline)
    except subprocess.TimeoutExpired:
        raise PreconditionError(
            "Primary inspection timed out.", code="engine_timeout", next_action="Check the work budget."
        ) from None
    _require({p.name for p in work.iterdir()} == {"request.json", "response.json"})
    checked = _validate(reply, part, request, True, work / "decisions.tsv")
    _require(primary.inventory(part) == before and installed_proof(engine) == proof)
    _require(time.monotonic() < deadline)
    return checked["roots"], checked["largest"]


def execute_part(
    engine: Engine,
    part: Part,
    primary: ReaderOutput,
    work: Path,
    *,
    deadline: float,
    second: ReaderOutput | None = None,
    agreement: Mapping[str, Any] | None = None,
    replay: tuple[Path, str] | None = None,
    compression: int | None = None,
    trusted_artifact: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compare two readers, decide after a trusted agreement, or replay a trusted result.

    Supply a new, private work directory for each call. On success, only a
    decision operation installs decisions.tsv or decisions.tsv.zst. The ledger owner supplies
    the committed agreement and a separately trusted digest for replay.
    """
    job = Job(part, primary, second, agreement, replay, compression, trusted_artifact)
    return _execute(engine, (job,), work, deadline, batch=False)[0]


@dataclass(frozen=True)
class Job:
    part: Part
    primary: ReaderOutput
    second: ReaderOutput | None = None
    agreement: Mapping[str, Any] | None = None
    replay: tuple[Path, str] | None = None
    compression: int | None = None
    trusted_artifact: Mapping[str, Any] | None = None

    @property
    def operation(self) -> str:
        return "compare" if self.second else "replay" if self.replay is not None else "decide"

    def inventory(self) -> list[dict[str, str]]:
        inputs = [self.primary] if self.second is None else [self.primary, self.second]
        return [reader.inventory(self.part) for reader in inputs]


@dataclass(frozen=True)
class _Prepared:
    job: Job
    request: bytes
    before: list[dict[str, str]]
    decisions: Path
    original: str | None

    def validate(self, reply: Any) -> dict[str, Any]:
        job = self.job
        files = {"request.json", "response.json"}
        if job.agreement is not None:
            files.add(self.decisions.name)
        _require({item.name for item in self.decisions.parent.iterdir()} == files)
        result = _validate(
            reply, job.part, self.request, job.agreement is None, self.decisions, job.compression
        )
        if job.agreement is not None:
            _require(
                result["roots"] == job.agreement["roots"] and result["largest"] == job.agreement["largest"]
            )
        if job.replay is not None:
            path, trusted = job.replay
            _require(
                result["digest"] == trusted
                and _digest(path, min(_LIMIT - 1, job.part.units * 2048)) == self.original
            )
            _require(
                result["decision_sha256"] == self.original
                if job.compression is None
                else result["artifact"] == job.trusted_artifact
            )
        _require(job.inventory() == self.before)
        return result


def _prepare(job: Job, stage: Path, *, inspecting: bool = False) -> _Prepared:
    part, primary, second, agreement = job.part, job.primary, job.second, job.agreement
    compression, replay, trusted_artifact = job.compression, job.replay, job.trusted_artifact
    if inspecting:
        _require(second is None and agreement is None and compression is None)
    else:
        _require((second is None) == (agreement is not None))
    _require(replay is None or agreement is not None)
    _require(compression is None or type(compression) is int and compression in (1, 3, 5))
    _require((trusted_artifact is not None) == (compression is not None and replay is not None))
    before = job.inventory()
    if second:
        _require(primary.directory != second.directory)
    if agreement is not None:
        _bound_agreement(part, agreement)
    request = canonical_json_bytes(
        {
            "schema": "bettong.stream/1",
            "operation": "inspect" if inspecting else job.operation,
            **part.fields(),
            "primary": str(primary.directory),
            "second": str(second.directory) if second else None,
            "roots": agreement["roots"] if agreement is not None else None,
            **({"compression": compression} if compression is not None else {}),
        }
    )
    _require(len(request) <= 65536)
    decisions = stage / ("decisions.tsv" if compression is None else "decisions.tsv.zst")
    original = None
    if replay is not None:
        path, trusted = replay
        _require(_hash(trusted))
        _private(path.parent)
        size = min(_LIMIT - 1, part.units * 2048)
        original = _digest(path, size)
        if trusted_artifact is not None:
            _require(
                canonical_json_bytes(trusted_artifact)
                == canonical_json_bytes(
                    {
                        "encoding": "zstd",
                        "level": compression,
                        "sha256": original,
                        "bytes": path.stat().st_size,
                    }
                )
            )
        with path.open("rb") as src, decisions.open("xb") as dst:
            while block := src.read(1 << 20):
                _require(dst.tell() + len(block) <= size)
                dst.write(block)
        _require(_digest(decisions, size) == original)
    return _Prepared(job, request, before, decisions, original)


@dataclass(frozen=True)
class Parallelism:
    """Native work reservation within a single process, excluding the supervisor.

    The caller must admit the whole process tree and enforce its actual limits.
    This reservation bounds scheduling, independently of observed peak RSS.
    """

    workers: int
    budget_bytes: int

    def __post_init__(self) -> None:
        _require(type(self.workers) is int and 1 <= self.workers <= 8)
        _require(
            type(self.budget_bytes) is int
            and self.workers * 1_000_000_000 <= self.budget_bytes < 16_000_000_000
        )


def _batch_replies(
    engine: Engine, stage: Path, items: list[_Prepared], deadline: float, parallel: Parallelism | None
) -> list[Any]:
    names = {"request.json", "response.json"}
    for item in items:
        folder = item.decisions.parent
        names.add(folder.name)
        with (folder / "request.json").open("xb") as handle:
            handle.write(item.request)
    version = 1 if parallel is None else 2
    data = canonical_json_bytes(
        {
            "schema": f"bettong.stream-batch/{version}",
            **(asdict(parallel) if parallel is not None else {}),
            "requests": [hashlib.sha256(item.request).hexdigest() for item in items],
        }
    )
    receipt = _run(engine, stage, data, deadline)
    _require({p.name for p in stage.iterdir()} == names)
    responses = []
    hashes = []
    for item in items:
        folder = item.decisions.parent
        _private(folder)
        _require(_digest(folder / "request.json", 65536) == hashlib.sha256(item.request).hexdigest())
        reply = folder / "response.json"
        raw = _read(reply, 65536)
        hashes.append(hashlib.sha256(raw).hexdigest())
        _require(_digest(reply, 65536) == hashes[-1])
        responses.append(loads_strict(raw))
    _require(
        receipt
        == {
            "schema": f"bettong.stream-batch-reply/{version}",
            "request_sha256": hashlib.sha256(data).hexdigest(),
            "responses": hashes,
        }
    )
    return responses


def inspect_batch(
    engine: Engine,
    items: tuple[tuple[Part, ReaderOutput], ...],
    work: Path,
    *,
    deadline: float,
    parallel: Parallelism,
) -> list[tuple[dict[str, str], int]]:
    """Inspect primary columns only. Never return agreement receipts for a single reader."""
    _require(type(items) is tuple and 1 <= len(items) <= 100 and type(parallel) is Parallelism)
    _require(
        all(
            type(item) is tuple and len(item) == 2 and type(item[0]) is Part and type(item[1]) is ReaderOutput
            for item in items
        )
    )
    jobs = tuple(Job(part, primary) for part, primary in items)
    checked = _execute(engine, jobs, work, deadline, batch=True, parallel=parallel, inspecting=True)
    return [(row["roots"], row["largest"]) for row in checked]


def execute_batch(
    engine: Engine, jobs: tuple[Job, ...], work: Path, *, deadline: float, parallel: Parallelism | None = None
) -> list[dict[str, Any]]:
    """Run one bounded phase in a new process. Only the owner's final manifest commits it."""
    return _execute(engine, jobs, work, deadline, batch=True, parallel=parallel)


def _execute(
    engine: Engine,
    jobs: tuple[Job, ...],
    work: Path,
    deadline: float,
    *,
    batch: bool,
    inspecting: bool = False,
    parallel: Parallelism | None = None,
) -> list[dict[str, Any]]:
    _require(0 < deadline - time.monotonic() <= 3600)
    _require(parallel is None or (batch and type(parallel) is Parallelism))
    _require(type(jobs) is tuple and 0 < len(jobs) <= 100)
    previous = last = ""
    for job in jobs:
        part = job.part
        part.fields()
        _require(
            (job.operation, part.plan, part.profile, job.compression)
            == (jobs[0].operation, jobs[0].part.plan, jobs[0].part.profile, jobs[0].compression)
        )
        _require(part.part > previous and part.first > last)
        previous, last = part.part, part.last
    proof = installed_proof(engine)
    try:
        _private(work)
        _require(not any(work.iterdir()))
        with ExitStack() as undo:
            with tempfile.TemporaryDirectory(dir=work) as scratch:
                stage = Path(scratch)
                items = []
                for i, job in enumerate(jobs):
                    _require(time.monotonic() < deadline)
                    folder = stage
                    if batch:
                        folder = stage / f"job-{i:03d}"
                        folder.mkdir(mode=0o700)
                    items.append(_prepare(job, folder, inspecting=inspecting))
                if batch:
                    replies = _batch_replies(engine, stage, items, deadline, parallel)
                else:
                    replies = [_run(engine, stage, items[0].request, deadline)]
                _require(installed_proof(engine) == proof)
                results = [item.validate(reply) for item, reply in zip(items, replies, strict=True)]
                _require(time.monotonic() <= deadline)
                if not inspecting and jobs[0].operation == "decide":
                    for i, item in enumerate(items):
                        dest = work
                        if batch:
                            dest = work / f"part-{i:06d}"
                            dest.mkdir(mode=0o700)
                            undo.callback(dest.rmdir)
                        decisions = item.decisions
                        decisions.chmod(0o400)
                        os.link(decisions, dest / decisions.name)
                        undo.callback((dest / decisions.name).unlink, missing_ok=True)
                        decisions.unlink()
                        sync_directory(dest)
                    if batch:
                        sync_directory(work)
                _require(time.monotonic() <= deadline)
            _require(time.monotonic() <= deadline)
            undo.pop_all()
            return results
    except subprocess.TimeoutExpired:
        raise PreconditionError(
            "Streaming deadline reached.",
            code="engine_timeout",
            next_action="Check the remaining runtime budget.",
        ) from None
    except OSError:
        raise ValidationError(
            "Streaming file operation failed.",
            code="stream_invalid",
            next_action="Inspect private staging and file identities.",
        ) from None
