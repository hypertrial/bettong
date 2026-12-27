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
    _require(0 < deadline - time.monotonic() <= 3600)
    _require((second is None) == (agreement is not None))
    _require(replay is None or agreement is not None)
    _require(compression is None or type(compression) is int and compression in (1, 3, 5))
    _require((trusted_artifact is not None) == (compression is not None and replay is not None))
    installed_proof(engine)
    operation = "compare" if second else "replay" if replay is not None else "decide"
    try:
        _private(work)
        _require(not any(work.iterdir()))
        inputs = [primary] if second is None else [primary, second]
        before = [reader.inventory(part) for reader in inputs]
        if second:
            _require(primary.directory != second.directory)
        roots = None
        if agreement is not None:
            roots = agreement.get("roots")
            _bound_agreement(part, agreement)
        request = canonical_json_bytes(
            {
                "schema": "bettong.stream/1",
                "operation": operation,
                **part.fields(),
                "primary": str(primary.directory),
                "second": str(second.directory) if second else None,
                "roots": roots,
                **({"compression": compression} if compression is not None else {}),
            }
        )
        with tempfile.TemporaryDirectory(dir=work) as scratch:
            stage = Path(scratch)
            filename = "decisions.tsv" if compression is None else "decisions.tsv.zst"
            decisions = stage / filename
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
            reply = _run(engine, stage, request, deadline)
            files = {"request.json", "response.json"}
            if agreement is not None:
                files.add(filename)
            _require({item.name for item in stage.iterdir()} == files)
            result = _validate(reply, part, request, second is not None, decisions, compression)
            if agreement is not None:
                _require(result["roots"] == roots and result["largest"] == agreement["largest"])
            if replay is not None:
                _require(
                    result["digest"] == trusted
                    and _digest(path, size) == original
                    and (
                        result["decision_sha256"] == original
                        if compression is None
                        else result["artifact"] == trusted_artifact
                    )
                )
            _require(before == [reader.inventory(part) for reader in inputs])
            _require(time.monotonic() <= deadline)
            if operation == "decide":
                decisions.chmod(0o400)
                os.link(decisions, work / filename)
                decisions.unlink()
                sync_directory(work)
            return result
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
