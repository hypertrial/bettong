"""Verify a relocated private bundle under an existing host transaction.

The host supplies authenticated, complete manifests, a fresh destination grant,
an immutable private directory and an external journal. It reserves and charges
the scan, including retries. Never take authority or identities from a copied
journal. This operation records local identities and makes no finding decision.
"""

import math
import re
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bettong.canonical import canonical_json_bytes, digest_of, seal_record, sha256_hex
from bettong.errors import PolicyDeniedError, ValidationError
from bettong.reconcile_preparation import Transaction
from bettong.stream_transfer import _directory, _read_private


@dataclass(frozen=True, slots=True)
class Entry:
    name: str
    sha256: str
    size: int


@dataclass(frozen=True, slots=True)
class Destination:
    root: Path
    originals: tuple[Entry, ...]
    assets: tuple[Entry, ...]
    case: str
    assignment: str
    execution: str
    handoff: str
    review: str | None
    installation: str
    grant: str


def _require(ok: object) -> None:
    if not ok:
        raise ValidationError("Destination verification failed.", code="restore_invalid")


def _auth(authorize: Callable[[], Destination], expected: Destination | None = None) -> Destination:
    try:
        current = authorize()
        if type(current) is Destination and (expected is None or current == expected):
            return current
    except Exception:
        pass
    raise PolicyDeniedError("Host authorization denied.", code="host_denied")


def _hash(value: object) -> bool:
    return type(value) is str and re.fullmatch("[a-f0-9]{64}", value) is not None


def _asset(kind: str, value: object) -> dict[str, Any]:
    data = canonical_json_bytes(value)
    _require(len(data) <= 8 << 20)
    return {"kind": kind, "sha256": sha256_hex(data), "bytes": len(data)}


def _entries(scope: Destination) -> dict[str, Entry]:
    _require(isinstance(scope.root, Path) and scope.root.is_absolute())
    _require(type(scope.case) is str and re.fullmatch("[a-z][a-z0-9_-]{0,63}", scope.case))
    _require(
        all(
            _hash(x)
            for x in (scope.assignment, scope.execution, scope.handoff, scope.installation, scope.grant)
        )
    )
    _require(scope.review is None or _hash(scope.review))
    result: dict[str, Entry] = {}
    total = 0
    for entries, maximum in ((scope.originals, 8 << 30), (scope.assets, 8 << 20)):
        _require(type(entries) is tuple and 0 < len(entries) <= 65536 - len(result))
        previous = ""
        for entry in entries:
            _require(type(entry) is Entry and type(entry.name) is str)
            _require(re.fullmatch("[a-zA-Z0-9][a-zA-Z0-9_.-]{0,119}", entry.name))
            _require(entry.name > previous and entry.name not in result and _hash(entry.sha256))
            _require(type(entry.size) is int and 0 <= entry.size <= maximum)
            total += entry.size
            _require(total <= 256 << 30)
            previous = entry.name
            result[entry.name] = entry
    return result


def _stat(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _scan(scope: Destination, deadline: float) -> tuple[tuple[int, ...], dict[str, Any]]:
    entries = _entries(scope)
    root = scope.root
    _directory(root)
    root_id = _stat(root)
    remaining = set(entries)
    for path in root.iterdir():
        _require(time.monotonic() < deadline and path.name in remaining)
        remaining.remove(path.name)
    _require(not remaining)
    seen = set()
    measured = {}
    for name, entry in entries.items():
        path = root / name
        before = _stat(path)
        _require(before[2] == entry.size)
        observed, identity = _read_private(path, deadline, expected_size=entry.size)
        _require(identity == before[:2] and identity not in seen)
        _require(observed == {"bytes": entry.size, "sha256": entry.sha256})
        seen.add(identity)
        measured[name] = before
    # Device, inode and nanosecond values can exceed the exact JSON counter range.
    return root_id, {name: [str(n) for n in identity] for name, identity in measured.items()}


def _unchanged(root: Path, root_id: tuple[int, ...], identities: dict[str, Any], deadline: float) -> None:
    # The host keeps the directory immutable. Detect replacements even during
    # reauthorization, commit and journal exit before returning any receipt.
    _directory(root)
    for name, identity in identities.items():
        _require(time.monotonic() < deadline and [str(n) for n in _stat(root / name)] == identity)
    _require(_stat(root) == root_id and time.monotonic() < deadline)


def _event(scope: Destination, identities: dict[str, Any]) -> dict[str, Any]:
    def manifest(entries: tuple[Entry, ...]) -> list[dict[str, Any]]:
        return [{"name": x.name, "sha256": x.sha256, "bytes": x.size} for x in entries]

    originals = manifest(scope.originals)
    assets = manifest(scope.assets)
    body = dict(
        assignment=scope.assignment,
        execution=scope.execution,
        handoff=scope.handoff,
        review=scope.review,
        originals=_asset("originals", originals),
        assets=_asset("assets", assets),
        installation=scope.installation,
        grant=scope.grant,
        location=digest_of(str(scope.root)),
        identities=_asset("identities", identities),
        replay=None,
    )
    receipt = seal_record(
        dict(
            schema="bettong.restore/1",
            case=scope.case,
            revision=1,
            predecessor=None,
            reason="initial",
            body=body,
        )
    )
    return dict(receipt=receipt, identities=identities, originals=originals, assets=assets)


def restore(
    *,
    authorize: Callable[[], Destination],
    journal: Callable[[], AbstractContextManager[Transaction]],
    deadline: float,
) -> dict[str, Any]:
    """Authenticate the destination before returning a new or retained restore event."""
    scope = _auth(authorize)
    try:
        _require(type(deadline) in (float, int) and math.isfinite(deadline) and time.monotonic() < deadline)
        with journal() as tx:
            _auth(authorize, scope)
            state = deepcopy(tx.load())
            events = state.setdefault("restores", {})
            _require(type(events) is dict)
            _auth(authorize, scope)
            root_id, identities = _scan(scope, deadline)
            event = _event(scope, identities)
            _auth(authorize, scope)
            _unchanged(scope.root, root_id, identities, deadline)
            if scope.grant in events:
                _require(canonical_json_bytes(events[scope.grant]) == canonical_json_bytes(event))
            else:
                events[scope.grant] = deepcopy(event)
                tx.commit(state)
        _auth(authorize, scope)
        _unchanged(scope.root, root_id, identities, deadline)
        return event["receipt"]
    except PolicyDeniedError:
        raise PolicyDeniedError("Host authorization denied.", code="host_denied") from None
    except Exception:
        raise ValidationError("Destination verification failed.", code="restore_invalid") from None
