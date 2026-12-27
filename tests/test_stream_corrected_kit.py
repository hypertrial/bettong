"""Corrected replay rejects unsafe requests before processing evidence."""

import time
from dataclasses import replace

import pytest

from bettong import stream_corrected_kit, stream_kit, stream_promoted
from bettong.errors import BettongError
from bettong.ledger import Ledger
from bettong.store import Store


def deadline():
    return time.monotonic() + 30


@pytest.fixture
def setup(tmp_path):
    root = tmp_path / "store"
    with Store(root):
        pass
    store = Store(root, readonly=True)
    path = root / "ledger.jsonl"
    path.write_bytes(b"fixture\n")
    path.chmod(0o600)
    ledger = Ledger(path)
    first = stream_kit.Trust(*[c * 64 for c in "abc"])
    previous = stream_promoted.Trust(first, "d" * 64, "e" * 64)
    subject = stream_kit.Trust(*[c * 64 for c in "f01"])
    trust = stream_corrected_kit.Trust(previous, "2" * 64, subject)
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    return store, ledger, trust, work


@pytest.mark.parametrize("invalid", ["", "A" * 64, "g" * 64, "0" * 63, None])
def test_invalid_previous_inventory_is_refused(setup, invalid):
    store, ledger, trust, _ = setup
    with pytest.raises(BettongError):
        stream_corrected_kit.index(
            store, ledger, replace(trust, previous_inventory=invalid), deadline=deadline()
        )


@pytest.mark.parametrize("until", [0, -1, float("nan"), float("inf")])
def test_invalid_index_deadline_is_refused(setup, until):
    store, ledger, trust, _ = setup
    with pytest.raises(BettongError):
        stream_corrected_kit.index(store, ledger, trust, deadline=until)


@pytest.mark.parametrize("fault", ["store", "ledger"])
def test_nonprivate_paths_are_refused(setup, fault):
    store, ledger, trust, _ = setup
    if fault == "store":
        store.root.chmod(0o755)
    else:
        ledger.path.chmod(0o644)
    with pytest.raises(BettongError):
        stream_corrected_kit.index(store, ledger, trust, deadline=deadline())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("workers", 0),
        ("workers", 9),
        ("workers", True),
        ("deadline", 0),
        ("deadline", float("nan")),
        ("inventory", "bad"),
        ("portable", 1),
    ],
)
def test_bad_replay_arguments_refused_without_writes(setup, field, value):
    store, ledger, trust, work = setup
    reservations = []
    args = dict(
        store=store,
        ledger=ledger,
        trust=trust,
        work=work,
        inventory="3" * 64,
        portable=False,
        workers=1,
        deadline=deadline(),
        reserve=reservations.append,
    )
    args[field] = value
    with pytest.raises(BettongError):
        stream_corrected_kit.replay(**args)
    assert not reservations and not list(work.iterdir())


@pytest.mark.parametrize(
    "fault", ["verification", "claim", "predecessor", "role", "phase", "action", "status", "outputs", "valid"]
)
def test_wrong_attestation_or_anchor_stops_before_assets(setup, monkeypatch, fault):
    store, ledger, trust, _ = setup
    last = {
        "hash": trust.subject.verification,
        "phase": "attest_publication",
        "status": "ok",
        "action": "verify corrected hourly evidence",
        "actor": {"role": "verifier"},
        "inputs": {
            "claim": trust.subject.claim,
            "supersedes": trust.previous.edition,
            "contract": "3" * 64,
            "stream_audit": "4" * 64,
        },
        "outputs": {"stream_verification": "5" * 64, "attest_publication_charge": "6" * 64},
    }
    if fault == "verification":
        last["hash"] = "9" * 64
    elif fault == "claim":
        last["inputs"]["claim"] = "9" * 64
    elif fault == "predecessor":
        last["inputs"]["supersedes"] = "9" * 64
    elif fault == "role":
        last["actor"]["role"] = "operator"
    elif fault == "outputs":
        last["outputs"].pop("stream_verification")
    elif fault != "valid":
        last[fault] = "other"
    monkeypatch.setattr(ledger, "events", lambda: [{}, {}, last])

    class ReachedAsset(Exception):
        pass

    def reached(*args):
        raise ReachedAsset

    monkeypatch.setattr(store, "get_asset", reached)
    with pytest.raises(ReachedAsset if fault == "valid" else BettongError):
        stream_corrected_kit.index(store, ledger, trust, deadline=deadline())


def test_stale_inventory_refused_before_reservation(setup, monkeypatch):
    from types import SimpleNamespace

    store, ledger, trust, work = setup
    monkeypatch.setattr(
        stream_corrected_kit, "_inputs", lambda *args: SimpleNamespace(files={"ledger.jsonl": ledger.path})
    )
    reservations = []
    with pytest.raises(BettongError):
        stream_corrected_kit.replay(
            store,
            ledger,
            trust,
            work,
            inventory="3" * 64,
            portable=False,
            workers=1,
            deadline=deadline(),
            reserve=reservations.append,
        )
    assert not reservations and not list(work.iterdir())
