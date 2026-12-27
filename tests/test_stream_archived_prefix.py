"""Archived replay admits only an authenticated store-owned ledger prefix."""

import time
from pathlib import Path

import pytest

from bettong import stream_kit, stream_promoted
from bettong.errors import BettongError
from bettong.ledger import Ledger
from bettong.store import Store


class ReachedLedger(Exception):
    pass


def test_archived_prefix_requires_exact_content_addressed_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "store"
    with Store(root) as writer:
        pin = writer.put_pack(iter([b"{}"]))
    trust = stream_promoted.Trust(stream_kit.Trust(*(["a" * 64] * 3)), "b" * 64, "c" * 64)
    path = root / "assets" / (pin + ".jsonl")
    outside = tmp_path / "other.jsonl"
    outside.write_bytes(path.read_bytes())

    def reached(_self: Ledger) -> list[dict[str, object]]:
        raise ReachedLedger

    monkeypatch.setattr(Ledger, "events", reached)
    with Store(root, readonly=True) as store:
        deadline = time.monotonic() + 30
        with pytest.raises(ReachedLedger):
            stream_promoted._checked(store, Ledger(path), trust, None, deadline, archived=True)
        with pytest.raises(BettongError):
            stream_promoted._checked(store, Ledger(outside), trust, None, deadline, archived=True)
        with pytest.raises(BettongError):
            stream_promoted._checked(store, Ledger(path), trust, tmp_path, deadline, archived=True)
        path.write_bytes(b'{"changed":true}\n')
        with pytest.raises(BettongError):
            stream_promoted._checked(store, Ledger(path), trust, None, deadline, archived=True)
