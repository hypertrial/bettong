"""A promoted correction replay refuses untrusted anchors and unsafe destinations."""

import time
from dataclasses import replace

import pytest

from bettong import stream_corrected_kit, stream_kit, stream_promoted, stream_replacement_kit
from bettong.errors import BettongError
from bettong.ledger import Ledger
from bettong.store import Store


def deadline():
    return time.monotonic() + 30


@pytest.fixture
def inputs(tmp_path):
    root = tmp_path / "store"
    with Store(root):
        pass
    store = Store(root, readonly=True)
    path = root / "ledger.jsonl"
    path.write_bytes(b"synthetic ledger\n")
    path.chmod(0o600)
    ledger = Ledger(path)
    first = stream_kit.Trust(*[x * 64 for x in "abc"])
    previous = stream_promoted.Trust(first, "d" * 64, "e" * 64)
    corrected = stream_kit.Trust(*[x * 64 for x in "f01"])
    paired = stream_corrected_kit.Trust(previous, "2" * 64, corrected)
    trust = stream_replacement_kit.Trust(paired, "3" * 64, "4" * 64, "5" * 64)
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    delivery = tmp_path / "delivery"
    delivery.mkdir(mode=0o700)
    return store, ledger, trust, work, delivery


@pytest.mark.parametrize("field", ["inventory", "edition", "promotion"])
@pytest.mark.parametrize("invalid", ["", "A" * 64, "g" * 64, "0" * 63, None])
def test_malformed_trust_rejected(inputs, field, invalid):
    store, ledger, trust, _, delivery = inputs
    with pytest.raises(BettongError):
        stream_replacement_kit.index(
            store, ledger, replace(trust, **{field: invalid}), delivery, deadline=deadline()
        )


def test_index_requires_delivery(inputs):
    store, ledger, trust, _, _ = inputs
    with pytest.raises(BettongError):
        stream_replacement_kit.index(store, ledger, trust, None, deadline=deadline())


@pytest.mark.parametrize("until", [0, -1, float("inf"), float("nan")])
def test_bad_deadline_refused(inputs, until):
    store, ledger, trust, _, delivery = inputs
    with pytest.raises(BettongError):
        stream_replacement_kit.index(store, ledger, trust, delivery, deadline=until)


@pytest.mark.parametrize("fault", ["nonprivate", "nonempty", "inside_store"])
def test_unsafe_work_refused_before_writes(inputs, fault):
    store, ledger, trust, work, delivery = inputs
    if fault == "nonprivate":
        work.chmod(0o755)
    elif fault == "nonempty":
        (work / "keep").write_text("keep")
    else:
        work = store.root / "scratch"
    reservations = []
    with pytest.raises(BettongError):
        stream_replacement_kit.replay(
            store,
            ledger,
            trust,
            work,
            inventory="6" * 64,
            delivery=delivery,
            workers=1,
            deadline=deadline(),
            reserve=reservations.append,
        )
    assert not reservations
    if fault == "nonempty":
        assert (work / "keep").read_text() == "keep"


@pytest.mark.parametrize("workers", [0, 9, True, None])
def test_invalid_workers_stop_before_evidence(inputs, monkeypatch, workers):
    store, ledger, trust, work, delivery = inputs
    monkeypatch.setattr(
        stream_replacement_kit, "_checked", lambda *a: pytest.fail("invalid workers reached evidence")
    )
    with pytest.raises(BettongError):
        stream_replacement_kit.replay(
            store,
            ledger,
            trust,
            work,
            inventory="6" * 64,
            delivery=delivery,
            workers=workers,
            deadline=deadline(),
            reserve=lambda _: None,
        )
    assert not list(work.iterdir())


def test_stale_inventory_blocks_replay_before_recomputation(inputs, monkeypatch):
    from types import SimpleNamespace

    store, ledger, trust, work, delivery = inputs
    monkeypatch.setattr(
        stream_replacement_kit, "_checked", lambda *a: SimpleNamespace(files={"ledger.jsonl": ledger.path})
    )
    monkeypatch.setattr(
        stream_corrected_kit, "replay", lambda *a, **k: pytest.fail("stale inventory recomputed")
    )
    reservations = []
    with pytest.raises(BettongError):
        stream_replacement_kit.replay(
            store,
            ledger,
            trust,
            work,
            inventory="6" * 64,
            delivery=delivery,
            workers=1,
            deadline=deadline(),
            reserve=reservations.append,
        )
    assert not reservations and not list(work.iterdir())


@pytest.mark.parametrize("fault", ["none", "inside_store", "inside_delivery"])
def test_export_refuses_invalid_destination_or_missing_delivery(inputs, tmp_path, monkeypatch, fault):
    store, ledger, trust, _, delivery = inputs
    destination = tmp_path / "export"
    if fault == "none":
        delivery = None
    elif fault == "inside_store":
        destination = store.root / "export"
    else:
        destination = delivery / "export"
    monkeypatch.setattr(
        stream_replacement_kit, "_checked", lambda *a: pytest.fail("unsafe export reached evidence")
    )
    with pytest.raises(BettongError):
        stream_replacement_kit.export(
            store,
            ledger,
            trust,
            delivery,
            destination,
            previous_delivery=delivery,
            inventory="6" * 64,
            deadline=deadline(),
            reserve=lambda _: None,
        )
    assert not destination.exists()


def test_invalid_replay_inventory_does_not_disclose_input(inputs):
    store, ledger, trust, work, delivery = inputs
    secret = "private-secret-not-a-digest"
    with pytest.raises(BettongError) as error:
        stream_replacement_kit.replay(
            store,
            ledger,
            trust,
            work,
            inventory=secret,
            delivery=delivery,
            workers=1,
            deadline=deadline(),
            reserve=lambda _: None,
        )
    assert secret not in str(error.value)


def test_promotion_anchor_checked_before_validating_event(inputs, monkeypatch):
    from bettong import stream_replacement

    store, ledger, trust, _, delivery = inputs
    event = {"hash": "9" * 64}
    monkeypatch.setattr(ledger, "events", lambda: [event])

    class ReachedValidation(Exception):
        pass

    def reached(*args):
        raise ReachedValidation

    monkeypatch.setattr(stream_replacement, "validate_event", reached)
    with pytest.raises(BettongError):
        stream_replacement_kit.index(store, ledger, trust, delivery, deadline=deadline())
    event["hash"] = trust.promotion
    with pytest.raises(ReachedValidation):
        stream_replacement_kit.index(store, ledger, trust, delivery, deadline=deadline())


def test_export_beneath_prior_delivery_refuses_without_touching_it(inputs, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bettong import stream_edition

    store, ledger, trust, _, delivery = inputs
    prior = tmp_path / "prior"
    prior.mkdir(mode=0o700)
    existing = prior / "edition.json"
    existing.write_bytes(b"retained evidence")
    existing.chmod(0o600)
    prior_event = {
        "hash": trust.paired.previous.promotion,
        "phase": "promote_publication",
        "status": "ok",
        "outputs": {
            "edition": trust.paired.previous.edition,
            "destination": stream_edition._destination(prior),
        },
    }
    monkeypatch.setattr(
        stream_replacement_kit, "_checked", lambda *a: SimpleNamespace(events=[prior_event], files={})
    )
    monkeypatch.setattr(
        stream_replacement_kit.stream_transfer,
        "export",
        lambda *a, **k: pytest.fail("export reached staging"),
    )
    reservations = []
    with pytest.raises(BettongError):
        stream_replacement_kit.export(
            store,
            ledger,
            trust,
            delivery,
            prior / "export",
            previous_delivery=prior,
            inventory="6" * 64,
            deadline=deadline(),
            reserve=reservations.append,
        )
    assert existing.read_bytes() == b"retained evidence"
    assert list(prior.iterdir()) == [existing]
    assert not reservations


@pytest.mark.parametrize("portable", [False, True])
@pytest.mark.parametrize(
    "fault", ["none", "wrong_bytes", "short_write", "changed_inventory", "ledger_changed"]
)
def test_consume_validates_bytes_and_final_integrity(inputs, monkeypatch, portable, fault):
    import hashlib
    from types import SimpleNamespace

    from bettong import stream_csv
    from bettong.canonical import digest_of

    store, ledger, trust, work, delivery = inputs
    files = {"ledger.jsonl": ledger.path}
    inventory = digest_of(stream_replacement_kit.stream_transfer.snapshot(files, deadline=deadline()))
    events = [{"hash": trust.promotion}]
    monkeypatch.setattr(ledger, "events", lambda: events)
    checked = SimpleNamespace(files=files, events=events[:], inputs=SimpleNamespace(contract={}, pins={}))
    monkeypatch.setattr(stream_replacement_kit, "_checked", lambda *a: checked)
    data = b"unit,claim\nexample,ok\n"
    csv = {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    monkeypatch.setattr(stream_replacement_kit, "replay", lambda *a, **k: {"evidence_csv": csv})
    verifications = []

    def verify(*args, **kwargs):
        verifications.append(True)
        if fault == "changed_inventory":
            raise BettongError("modified")

    monkeypatch.setattr(stream_replacement_kit.stream_transfer, "verify", verify)
    monkeypatch.setattr(
        stream_csv, "pieces", lambda *a, **k: iter([b"X" * len(data) if fault == "wrong_bytes" else data])
    )
    written = []

    def write(piece):
        written.append(piece)
        if fault == "changed_inventory" and not portable:
            ledger.path.write_bytes(b"changed")
        if fault == "ledger_changed":
            events.append({"hash": "9" * 64})
        return len(piece) - 1 if fault == "short_write" else len(piece)

    args = dict(
        inventory=inventory,
        delivery=None if portable else delivery,
        workers=1,
        deadline=deadline(),
        reserve=lambda _: None,
        write=write,
    )
    if fault == "none":
        receipt = stream_replacement_kit.consume_csv(store, ledger, trust, work, **args)
        assert receipt["edition"] == trust.edition and receipt["evidence_csv"] == csv
        assert bool(verifications) is portable
    else:
        with pytest.raises(BettongError):
            stream_replacement_kit.consume_csv(store, ledger, trust, work, **args)
    assert len(written) == 1


def test_consume_rejects_boolean_acknowledgement(inputs, monkeypatch):
    import hashlib
    from types import SimpleNamespace

    from bettong import stream_csv
    from bettong.canonical import digest_of

    store, ledger, trust, work, delivery = inputs
    files = {"ledger.jsonl": ledger.path}
    inventory = digest_of(stream_replacement_kit.stream_transfer.snapshot(files, deadline=deadline()))
    checked = SimpleNamespace(files=files, events=[], inputs=SimpleNamespace(contract={}, pins={}))
    monkeypatch.setattr(ledger, "events", lambda: [])
    monkeypatch.setattr(stream_replacement_kit, "_checked", lambda *a: checked)
    monkeypatch.setattr(
        stream_replacement_kit,
        "replay",
        lambda *a, **k: {"evidence_csv": {"bytes": 1, "sha256": hashlib.sha256(b"x").hexdigest()}},
    )
    monkeypatch.setattr(stream_csv, "pieces", lambda *a, **k: iter([b"x"]))
    with pytest.raises(BettongError):
        stream_replacement_kit.consume_csv(
            store,
            ledger,
            trust,
            work,
            inventory=inventory,
            delivery=delivery,
            workers=1,
            deadline=deadline(),
            reserve=lambda _: None,
            write=lambda _: True,
        )
