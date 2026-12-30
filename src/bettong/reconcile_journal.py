"""Private preparation snapshots behind a supervisor's serialized head authority."""

import os
import re
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any, Protocol

from bettong.canonical import canonical_json_bytes, digest_of, loads_strict, sha256_hex, sync_directory
from bettong.errors import PolicyDeniedError, PreconditionError
from bettong.reconcile_preparation import Transaction

_MAX = 8 << 20


class Anchor(Protocol):
    """External authority for the entire assignment lineage held exclusively until the transaction exits.

    Missing authority must raise. Only the first assignment of a new lineage has a null head.
    Advance must durably compare and swap before returning, even if a later
    operation fails. The head and lock live outside the snapshot directory.
    """

    def current(self) -> str | None: ...

    def advance(self, prior: str | None, successor: str) -> None: ...


def _deny() -> PolicyDeniedError:
    return PolicyDeniedError("Journal unavailable.", code="host_denied")


def _private(path: Path, *, directory: bool) -> None:
    meta = path.lstat()
    if (
        meta.st_uid != os.getuid()
        or meta.st_mode & 0o077
        or (directory and not stat.S_ISDIR(meta.st_mode))
        or (not directory and (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_size > _MAX))
    ):
        raise _deny()


def _history(state: dict[str, Any]) -> list[bytes]:
    history = state.get("exposures")
    if not isinstance(history, list):
        raise _deny()
    prior = None
    records = []
    for event in history:
        if (
            not isinstance(event, dict)
            or "prior" not in event
            or event["prior"] != prior
            or not event.get("source")
            or not event.get("principal")
        ):
            raise _deny()
        prior = digest_of(event)
        records.append(canonical_json_bytes(event))
    if "exposure_head" in state and state["exposure_head"] != prior:
        raise _deny()
    return records


class _Snapshot:
    def __init__(self, root: Path, anchor: Anchor, assignment: str) -> None:
        self.root = root
        self.anchor = anchor
        self.assignment = assignment
        self.prior = anchor.current()
        self.loaded = False
        self.active = True
        self.history: list[bytes] = []

    def load(self) -> dict[str, Any]:
        if not self.active or self.loaded or not self.prior or not re.fullmatch("[0-9a-f]{64}", self.prior):
            raise _deny()
        path = self.root / self.prior
        _private(path, directory=False)
        raw = path.read_bytes()
        if sha256_hex(raw) != self.prior:
            raise _deny()
        value = loads_strict(raw)
        if (
            not isinstance(value, dict)
            or value.keys() != {"schema", "prior", "state"}
            or value["schema"] != "bettong.preparation-snapshot/1"
            or canonical_json_bytes(value) != raw
            or not isinstance(value["state"], dict)
            or value["state"].get("assignment") != self.assignment
        ):
            raise _deny()
        state: dict[str, Any] = value["state"]
        self.history = _history(state)
        self.loaded = True
        return state

    def commit(self, state: dict[str, Any]) -> None:
        if not self.active or not self.loaded or state.get("assignment") != self.assignment:
            raise _deny()
        if _history(state)[: len(self.history)] != self.history:
            raise _deny()
        self.loaded = False
        raw = canonical_json_bytes(
            dict(schema="bettong.preparation-snapshot/1", prior=self.prior, state=state)
        )
        if len(raw) > _MAX:
            raise _deny()
        key = sha256_hex(raw)
        path = self.root / key
        if path.exists() or path.is_symlink():
            _private(path, directory=False)
            if path.read_bytes() != raw:
                raise _deny()
        else:
            with tempfile.NamedTemporaryFile(dir=self.root, delete=False) as staged:
                staged.write(raw)
                staged.flush()
                os.fsync(staged.fileno())
            os.replace(staged.name, path)
        sync_directory(self.root)
        self.active = False
        self.anchor.advance(self.prior, key)


class PreparationJournal:
    """Stage private immutable snapshots, then publish only via the external head.

    The supervisor provisions a trusted, exclusive directory in its own protected
    namespace and authenticates the assignment and head service before use. Roles
    must never be able to access the store or supply any of these parameters.
    """

    def __init__(
        self, root: Path, assignment: str, authority: Callable[[], AbstractContextManager[Anchor]]
    ) -> None:
        self.root = root
        self.assignment = assignment
        self.authority = authority
        self._local = threading.local()

    @contextmanager
    def _locked(self) -> Iterator[_Snapshot]:
        if getattr(self._local, "anchor", None) is not None:
            raise _deny()
        try:
            with self.authority() as anchor:
                if not self.root.is_absolute() or self.root.resolve(strict=True) != self.root:
                    raise _deny()
                _private(self.root, directory=True)
                snap = _Snapshot(self.root, anchor, self.assignment)
                self._local.anchor = anchor
                try:
                    yield snap
                finally:
                    self._local.anchor = None
                    snap.active = False
        except (OSError, ValueError, TypeError, PreconditionError):
            raise _deny() from None

    def initialize(self) -> None:
        """Assign once, never recreate authority on a failed or missing read."""
        with self._locked() as snap:
            if snap.prior is not None:
                raise _deny()
            snap.loaded = True
            snap.commit(
                dict(
                    assignment=self.assignment,
                    roles={},
                    receipts={},
                    independence_lost=False,
                    head=None,
                    exposures=[],
                )
            )

    def supersede(self, previous_assignment: str, previous_head: str) -> None:
        """Switch the same authenticated lineage to a fresh assignment.

        The supervisor authorizes succession and pins the exact predecessor.
        Advancing the shared head also closes the old assignment to writes.
        Preserve all prior source exposures even when member names change.
        """
        with self._locked() as snap:
            if previous_assignment == self.assignment or not previous_head or previous_head != snap.prior:
                raise _deny()
            snap.assignment = previous_assignment
            old = snap.load()
            snap.assignment = self.assignment
            snap.commit(
                dict(
                    assignment=self.assignment,
                    roles={},
                    receipts={},
                    head=None,
                    independence_lost=old.get("independence_lost") is not False,
                    predecessor=previous_head,
                    exposures=old["exposures"],
                    exposure_head=digest_of(old["exposures"][-1]) if old["exposures"] else None,
                )
            )

    def previously_exposed(self, principal: str, source: str) -> bool:
        """Host-only conservative check on stable source identity across editions."""
        if not principal or not source:
            raise _deny()
        # Synchronous live authorization runs before, during and after a
        # transition. Re-read the published head under an already held lock,
        # without touching the mutable working state or reacquiring the lock.
        anchor = getattr(self._local, "anchor", None)
        if anchor is not None:
            state = _Snapshot(self.root, anchor, self.assignment).load()
        else:
            with self._locked() as snap:
                state = snap.load()
        if state.get("independence_lost") is not False:
            raise _deny()
        return any(e["principal"] == principal and e["source"] == source for e in state["exposures"])

    @contextmanager
    def transaction(self) -> Iterator[Transaction]:
        with self._locked() as snap:
            yield snap
