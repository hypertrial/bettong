"""Externally pinned private promotion replay must fail closed."""

import time
from types import SimpleNamespace

import pytest

from bettong import stream_kit, stream_promoted
from bettong.canonical import digest_of
from bettong.errors import BettongError


def test_checked_rejects_untrusted_promotion_before_ledger_access(tmp_path):
    store = SimpleNamespace(readonly=True, root=tmp_path)
    ledger = SimpleNamespace(path=tmp_path / "ledger")
    subject = stream_kit.Trust("a" * 64, "b" * 64, "c" * 64)
    for invalid in ("", "g" * 64, "A" * 64):
        trust = stream_promoted.Trust(subject, invalid, "d" * 64)
        with pytest.raises(BettongError):
            stream_promoted._checked(store, ledger, trust, None, time.monotonic() + 30)


@pytest.mark.parametrize("fault", ["none", "inventory", "edition", "ledger", "work"])
def test_replay_requires_matching_inventory_edition_and_stable_head(tmp_path, monkeypatch, fault):
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    if fault == "work":
        (work / "extra").write_text("not empty")
    edition = {"claim": {"evidence_csv": {"sha256": "a" * 64, "bytes": 4}}}
    subject = stream_kit.Trust("b" * 64, "c" * 64, "d" * 64)
    trust = stream_promoted.Trust(subject, digest_of(edition), "e" * 64)
    events = [{"hash": trust.promotion}]
    ledger = SimpleNamespace(events=lambda: events if fault != "ledger" else [{"hash": "changed"}])
    inputs = SimpleNamespace(
        contract={},
        audit={
            "example": {},
            "engine": "engine",
            "counts": {"processed": 2},
            "verdict_totals": {},
            "reasons": {},
        },
    )
    checked = SimpleNamespace(
        inputs=inputs,
        archived=object(),
        files={},
        edition=edition,
        actor=object(),
        policy=object(),
        events=events,
    )

    def local(*args, archived):
        assert archived is False
        return checked

    monkeypatch.setattr(stream_promoted, "_checked", local)
    monkeypatch.setattr(stream_promoted.stream_transfer, "snapshot", lambda *args, **kwargs: {})
    rebuilt = edition if fault != "edition" else {"claim": {"evidence_csv": {"sha256": "f" * 64, "bytes": 4}}}
    monkeypatch.setattr(stream_promoted.stream_edition, "prepare", lambda *args, **kwargs: rebuilt)
    inventory = digest_of({}) if fault != "inventory" else "f" * 64

    def call():
        return stream_promoted.replay(
            SimpleNamespace(root=tmp_path / "store"),
            ledger,
            trust,
            work,
            inventory=inventory,
            delivery=tmp_path / "delivery",
            workers=1,
            deadline=time.monotonic() + 30,
            reserve=lambda _: None,
        )

    if fault == "none":
        result = call()
        assert result["claim"] == subject.claim and result["edition"] == trust.edition
        assert result["recomputed"] == 2 and result["portable"] is False
    else:
        with pytest.raises(BettongError):
            call()
