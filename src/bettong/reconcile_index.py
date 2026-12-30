"""Read previously replayed findings from pinned private handoff artifacts."""

import hashlib
import os
import re
import stat
from itertools import groupby
from pathlib import Path
from typing import Any

from bettong import reconcile
from bettong.canonical import canonical_json_bytes, loads_strict
from bettong.errors import BettongError


def _private(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    if (
        info.st_uid != os.getuid()
        or info.st_mode & 0o077
        or (
            not stat.S_ISDIR(info.st_mode)
            if directory
            else not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
        )
    ):
        raise reconcile._mismatch()


def _identity(info: os.stat_result) -> list[int]:
    return [
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
        info.st_mode,
        info.st_uid,
        info.st_nlink,
    ]


def capture_identity(plan: str, report: str, index: str) -> dict[str, Any]:
    """Verify complete artifact hashes and capture identity for trusted external retention."""
    if any(not isinstance(x, str) or not re.fullmatch(r"[0-9a-f]{64}", x) for x in (plan, report, index)):
        raise reconcile._invalid()
    root = Path.cwd() / (".bettong-" + plan)
    ipath = root / index / "assets" / (index + ".json")
    rpath = root / report / "raw" / report
    try:
        for directory in (root, root / index, ipath.parent, root / report, rpath.parent):
            _private(directory, directory=True)
        for path in (ipath, rpath):
            _private(path, directory=False)
        identities = []
        data = []
        for path, expected in ((ipath, index), (rpath, report)):
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
                before = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(before.st_mode)
                    or before.st_uid != os.getuid()
                    or before.st_mode & 0o077
                    or before.st_nlink != 1
                    or before.st_size > reconcile._MAX_ASSET
                ):
                    raise reconcile._mismatch()
                raw = stream.read(reconcile._MAX_ASSET + 1)
                after = os.fstat(stream.fileno())
                if (
                    len(raw) != before.st_size
                    or hashlib.sha256(raw).hexdigest() != expected
                    or _identity(before) != _identity(after)
                    or not os.path.samestat(after, path.lstat())
                ):
                    raise reconcile._mismatch()
                identities.append(_identity(after))
                data.append(raw)
        manifest = loads_strict(data[0])
        if (
            not isinstance(manifest, dict)
            or manifest.get("schema") != "bettong.reconciliation-index/1"
            or manifest.get("plan") != plan
            or manifest.get("report") != report
            or not isinstance(manifest.get("entries"), list)
        ):
            raise reconcile._mismatch()
        # Entries are contiguous by job in the canonical index. Keep only the
        # byte ranges and pins in the external receipt, never the full manifest.
        blocks = []
        first = position = 0
        for job, group in groupby(manifest.pop("entries"), key=lambda entry: entry["job"]):
            entries = list(group)
            raw = canonical_json_bytes(entries)[1:-1]
            position = data[0].index(raw, position)
            blocks.append(
                {
                    "job": job,
                    "first": first,
                    "count": len(entries),
                    "exceptions": sum(entry["exception"] for entry in entries),
                    "offset": position,
                    "length": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                }
            )
            first += len(entries)
            position += len(raw)
        return {
            "schema": "bettong.reconciliation-identity/1",
            "plan": plan,
            "report": report,
            "index": index,
            "index_stat": identities[0],
            "report_stat": identities[1],
            "manifest": manifest,
            "blocks": blocks,
        }
    except (OSError, KeyError, TypeError, ValueError, BettongError):
        raise reconcile._mismatch() from None


def _sparse(
    path: Path,
    identity: dict[str, Any],
    job: int | None,
    ordinal: int | None,
    offset: int,
    limit: int,
    all_rows: bool,
) -> list[tuple[int, dict[str, Any]]]:
    selected = []
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb", buffering=0) as stream:
        if _identity(os.fstat(stream.fileno())) != identity["index_stat"]:
            raise reconcile._mismatch()
        for block in identity["blocks"]:
            if job is not None and job != block["job"]:
                continue
            first = block["first"]
            if ordinal is not None:
                if not first <= ordinal < first + block["count"]:
                    continue
            elif offset >= block["count" if all_rows else "exceptions"]:
                offset -= block["count" if all_rows else "exceptions"]
                continue
            stream.seek(block["offset"])
            raw = stream.read(block["length"])
            if hashlib.sha256(raw).hexdigest() != block["sha256"]:
                raise reconcile._mismatch()
            entries = loads_strict(b"[" + raw + b"]")
            if ordinal is not None:
                selected.append((ordinal, entries[ordinal - first]))
                break
            matches = [(i, entry) for i, entry in enumerate(entries, first) if all_rows or entry["exception"]]
            selected.extend(matches[offset : offset + limit - len(selected)])
            if len(selected) == limit:
                break
            offset = 0
        if _identity(os.fstat(stream.fileno())) != identity["index_stat"]:
            raise reconcile._mismatch()
    if ordinal is not None and not selected:
        raise reconcile._invalid()
    return selected


def lookup(
    plan: str,
    evidence: str,
    report: str,
    index: str,
    *,
    job: int | None = None,
    ordinal: int | None = None,
    offset: int = 0,
    limit: int = 10,
    all_rows: bool = False,
    identity: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Retrieve existing evidence by global ordinal or page of exceptions, without replay.

    All four digests must be retained external pins. Raises reconciliation_invalid for
    invalid selectors and reconciliation_mismatch for missing or changed artifacts.
    Identity must come from trusted external retention of capture_identity output; never
    accept it from the handoff store. This operation does not verify proofs or sources anew.
    """
    if any(
        not isinstance(x, str) or not re.fullmatch(r"[0-9a-f]{64}", x)
        for x in (plan, evidence, report, index)
    ):
        raise reconcile._invalid()
    if type(all_rows) is not bool or (all_rows and (ordinal is not None or job is not None)):
        raise reconcile._invalid()
    if any(type(x) is not int or x < 0 for x in (offset, limit)) or not 1 <= limit <= 100:
        raise reconcile._invalid()
    if any(x is not None and (type(x) is not int or x < 0) for x in (job, ordinal)):
        raise reconcile._invalid()
    root = Path.cwd() / (".bettong-" + plan)
    index_root = root / index
    report_root = root / report
    try:
        for directory in (root, index_root, index_root / "assets", report_root, report_root / "raw"):
            _private(directory, directory=True)
        _private(index_root / "assets" / (index + ".json"), directory=False)
        path = report_root / "raw" / report
        _private(path, directory=False)
        if identity is None:
            manifest = reconcile._asset(index_root, index)
        else:
            if (
                identity.get("schema") != "bettong.reconciliation-identity/1"
                or identity.get("plan") != plan
                or identity.get("report") != report
                or identity.get("index") != index
                or _identity((index_root / "assets" / (index + ".json")).lstat())
                != identity.get("index_stat")
            ):
                raise reconcile._mismatch()
            manifest = identity["manifest"] | {"entries": []}
        if set(manifest) != {"schema", "plan", "evidence", "report", "entries"} or any(
            (
                manifest["schema"] != "bettong.reconciliation-index/1",
                manifest["plan"] != plan,
                manifest["evidence"] != evidence,
                manifest["report"] != report,
                not isinstance(manifest["entries"], list),
            )
        ):
            raise reconcile._mismatch()
        entries = manifest["entries"]
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            before = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.getuid()
                or before.st_mode & 0o077
                or before.st_nlink != 1
                or before.st_size > reconcile._MAX_ASSET
            ):
                raise reconcile._mismatch()
            if identity is None:
                digest = hashlib.sha256()
                while chunk := stream.read(65536):
                    digest.update(chunk)
                if digest.hexdigest() != report:
                    raise reconcile._mismatch()
            elif _identity(before) != identity.get("report_stat"):
                raise reconcile._mismatch()
            if identity is not None:
                selected = _sparse(
                    index_root / "assets" / (index + ".json"), identity, job, ordinal, offset, limit, all_rows
                )
            elif ordinal is not None:
                if ordinal >= len(entries) or (job is not None and entries[ordinal]["job"] != job):
                    raise reconcile._invalid()
                selected = [(ordinal, entries[ordinal])]
            else:
                selected = [
                    (i, entry)
                    for i, entry in enumerate(entries)
                    if (all_rows or entry["exception"]) and (job is None or entry["job"] == job)
                ][offset : offset + limit]
            findings = []
            for i, entry in selected:
                if (
                    set(entry) != {"job", "plan", "evidence", "exception", "offset", "length", "sha256"}
                    or type(entry["offset"]) is not int
                    or type(entry["length"]) is not int
                    or entry["offset"] < 0
                    or entry["length"] < 0
                    or entry["offset"] + entry["length"] > before.st_size
                ):
                    raise reconcile._mismatch()
                stream.seek(entry["offset"])
                raw = stream.read(entry["length"])
                if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                    raise reconcile._mismatch()
                item = loads_strict(raw)
                if not isinstance(item, dict):
                    raise reconcile._mismatch()
                findings.append(
                    {
                        "ordinal": i,
                        "finding": item
                        | {"job": entry["job"], "plan": entry["plan"], "evidence": entry["evidence"]},
                    }
                )
            after = os.fstat(stream.fileno())
            if _identity(before) != _identity(after) or not os.path.samestat(after, path.lstat()):
                raise reconcile._mismatch()
        if identity is not None and _identity(
            (index_root / "assets" / (index + ".json")).lstat()
        ) != identity.get("index_stat"):
            raise reconcile._mismatch()
        return {
            "schema": "bettong.reconciliation-lookup/1",
            "plan": plan,
            "evidence": evidence,
            "report": report,
            "index": index,
            "mode": "existing evidence",
            "findings": findings,
        }
    except (OSError, KeyError, TypeError, ValueError, BettongError) as exc:
        if isinstance(exc, BettongError) and exc.code == "reconciliation_invalid":
            raise
        raise reconcile._mismatch() from None
