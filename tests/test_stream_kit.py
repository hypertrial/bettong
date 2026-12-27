"""Private replay must refuse untrusted identities and unsafe evidence before use."""

import os
import time
from dataclasses import replace

import pytest

from bettong import stream_kit
from bettong.errors import BettongError
from bettong.ledger import Ledger
from bettong.store import Store


@pytest.fixture
def inputs(tmp_path, monkeypatch):
    root = tmp_path / "store"
    with Store(root):
        pass
    store = Store(root, readonly=True)
    path = root / "ledger.jsonl"
    path.write_bytes(b"fixture\n")
    path.chmod(0o600)
    ledger = Ledger(path)
    claim, candidate, verification = (c * 64 for c in "abc")
    trust = stream_kit.Trust(claim, candidate, verification)
    last = {
        "hash": verification,
        "phase": "attest_publication",
        "status": "ok",
        "action": "verify hourly evidence",
        "actor": {"role": "verifier"},
        "inputs": {"claim": claim, "contract": "d" * 64, "registry": "e" * 64},
        "outputs": {"stream_verification": "f" * 64, "verification_checkpoint": "0" * 64},
    }
    events = [{}, {}, last]
    monkeypatch.setattr(ledger, "events", lambda: events)
    return store, ledger, trust, events


def until():
    return time.monotonic() + 30


@pytest.mark.parametrize("field", ["claim", "candidate", "verification"])
@pytest.mark.parametrize("bad", ["", "A" * 64, "0" * 63, "g" * 64, None])
def test_invalid_trust_digest_refused_before_evidence_access(inputs, monkeypatch, field, bad):
    store, ledger, trust, _ = inputs
    monkeypatch.setattr(ledger, "events", lambda: pytest.fail("invalid trust read the ledger"))
    with pytest.raises(BettongError):
        stream_kit.index(store, ledger, replace(trust, **{field: bad}), deadline=until())


@pytest.mark.parametrize("deadline", [0, -1, float("nan"), float("inf")])
def test_bad_deadline_refused_before_evidence_access(inputs, monkeypatch, deadline):
    store, ledger, trust, _ = inputs
    monkeypatch.setattr(ledger, "events", lambda: pytest.fail("invalid deadline read the ledger"))
    with pytest.raises(BettongError):
        stream_kit.index(store, ledger, trust, deadline=deadline)


@pytest.mark.parametrize("fault", ["claim", "verification", "phase", "status", "action", "role", "outputs"])
def test_forged_final_attestation_refused_before_assets(inputs, monkeypatch, fault):
    store, ledger, trust, events = inputs
    last = events[-1]
    if fault == "claim":
        last["inputs"]["claim"] = "0" * 64
    elif fault == "verification":
        last["hash"] = "0" * 64
    elif fault == "role":
        last["actor"]["role"] = "operator"
    elif fault == "outputs":
        del last["outputs"]["stream_verification"]
    else:
        last[fault] = "other"
    monkeypatch.setattr(store, "_object", lambda *args: pytest.fail("forged attestation opened an asset"))
    with pytest.raises(BettongError):
        stream_kit.index(store, ledger, trust, deadline=until())


def test_valid_final_event_reaches_asset_validation(inputs, monkeypatch):
    store, ledger, trust, _ = inputs

    class AssetReached(Exception):
        pass

    def reached(*args):
        raise AssetReached

    monkeypatch.setattr(store, "_object", reached)
    with pytest.raises(AssetReached):
        stream_kit.index(store, ledger, trust, deadline=until())


@pytest.mark.parametrize("count", [0, 1, 2])
def test_short_ledger_refused(inputs, count):
    store, ledger, trust, events = inputs
    del events[count:]
    with pytest.raises(BettongError):
        stream_kit.index(store, ledger, trust, deadline=until())


@pytest.mark.parametrize("fault", ["oversize", "hardlink", "symlink", "nonprivate"])
def test_unsafe_ledger_refused_before_reading_events(inputs, monkeypatch, fault):
    store, ledger, trust, _ = inputs
    path = ledger.path
    if fault == "oversize":
        with path.open("wb") as file:
            file.truncate((16 << 20) + 1)
    elif fault == "hardlink":
        os.link(path, path.parent / "alias")
    elif fault == "symlink":
        path.rename(path.parent / "real")
        path.symlink_to(path.parent / "real")
    else:
        path.parent.chmod(0o755)
    monkeypatch.setattr(ledger, "events", lambda: pytest.fail("unsafe ledger was read"))
    with pytest.raises(BettongError):
        stream_kit.index(store, ledger, trust, deadline=until())


def replay_args(inputs, tmp_path):
    store, ledger, trust, _ = inputs
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    reservations = []
    return {
        "store": store,
        "ledger": ledger,
        "trust": trust,
        "work": work,
        "inventory": "f" * 64,
        "portable": False,
        "workers": 1,
        "deadline": until(),
        "reserve": reservations.append,
    }, reservations


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("inventory", "bad"),
        ("inventory", "A" * 64),
        ("workers", 0),
        ("workers", 9),
        ("workers", True),
        ("portable", 1),
        ("deadline", 0),
        ("deadline", float("nan")),
    ],
)
def test_replay_bad_arguments_cannot_begin(inputs, tmp_path, monkeypatch, field, value):
    args, reservations = replay_args(inputs, tmp_path)
    args[field] = value
    monkeypatch.setattr(stream_kit, "_inputs", lambda *a: pytest.fail("invalid request reached evidence"))
    with pytest.raises(BettongError):
        stream_kit.replay(**args)
    assert reservations == []
    assert list(args["work"].iterdir()) == []


@pytest.mark.parametrize("fault", ["nonprivate", "not_empty", "inside_store"])
def test_unsafe_work_directory_cannot_begin(inputs, tmp_path, monkeypatch, fault):
    args, reservations = replay_args(inputs, tmp_path)
    if fault == "nonprivate":
        args["work"].chmod(0o755)
    elif fault == "not_empty":
        (args["work"] / "keep").write_bytes(b"keep")
    else:
        args["work"] = args["store"].root / "scratch"
    monkeypatch.setattr(stream_kit, "_inputs", lambda *a: pytest.fail("unsafe work reached evidence"))
    with pytest.raises(BettongError):
        stream_kit.replay(**args)
    assert reservations == []
    if fault == "not_empty":
        assert (args["work"] / "keep").read_bytes() == b"keep"


def test_substituted_inventory_is_refused_before_reservation(inputs, tmp_path, monkeypatch):
    from types import SimpleNamespace

    args, reservations = replay_args(inputs, tmp_path)
    path = args["ledger"].path
    monkeypatch.setattr(stream_kit, "_inputs", lambda *a: SimpleNamespace(files={"ledger.jsonl": path}))
    with pytest.raises(BettongError):
        stream_kit.replay(**args)
    assert reservations == []
    assert list(args["work"].iterdir()) == []
    assert path.read_bytes() == b"fixture\n"


def test_portable_replay_requires_ledger_in_export_root(inputs, tmp_path, monkeypatch):
    args, reservations = replay_args(inputs, tmp_path)
    args["portable"] = True
    args["ledger"] = Ledger(tmp_path / "other-ledger")
    monkeypatch.setattr(stream_kit.stream_transfer, "verify", lambda *a, **k: pytest.fail("wrong ledger"))
    with pytest.raises(BettongError):
        stream_kit.replay(**args)
    assert reservations == []


def test_index_authenticates_inventory_and_rechecks_ledger(inputs, monkeypatch):
    from types import SimpleNamespace

    from bettong.canonical import digest_of

    store, ledger, trust, events = inputs
    files = {"ledger.jsonl": ledger.path}
    monkeypatch.setattr(stream_kit, "_inputs", lambda *a: SimpleNamespace(files=files, events=events[:]))
    expected = digest_of(stream_kit.stream_transfer.snapshot(files, deadline=until()))
    assert stream_kit.index(store, ledger, trust, deadline=until()) == expected

    original_snapshot = stream_kit.stream_transfer.snapshot

    def change_head(*args, **kwargs):
        inventory = original_snapshot(*args, **kwargs)
        events.append({"phase": "unexpected"})
        return inventory

    monkeypatch.setattr(stream_kit.stream_transfer, "snapshot", change_head)
    with pytest.raises(BettongError):
        stream_kit.index(store, ledger, trust, deadline=until())


def test_reservation_failure_prevents_recomputation_and_writes(inputs, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from bettong.canonical import digest_of
    from bettong.errors import ValidationError

    args, reservations = replay_args(inputs, tmp_path)
    files = {"ledger.jsonl": args["ledger"].path}
    args["inventory"] = digest_of(stream_kit.stream_transfer.snapshot(files, deadline=until()))
    fake = SimpleNamespace(
        files=files, audit={"verdict_totals": {"UNSAT": 0}}, pins={}, contract={}, largest=1
    )
    monkeypatch.setattr(stream_kit, "_inputs", lambda *a: fake)
    monkeypatch.setattr(
        stream_kit.stream_audit, "build", lambda *a, **k: pytest.fail("recomputed without capacity")
    )

    def refuse(amount):
        reservations.append(amount)
        raise ValidationError("no capacity", code="budget_exceeded", next_action="free capacity")

    args["reserve"] = refuse
    with pytest.raises(BettongError):
        stream_kit.replay(**args)
    assert len(reservations) == 1 and reservations[0] > 0
    assert list(args["work"].iterdir()) == []


def test_disconnected_finding_keeps_original_and_text(tmp_path):
    from bettong import findings, stream_transfer
    from bettong.canonical import digest_of

    root = tmp_path / "source"
    destination = tmp_path / "copy"
    with Store(root) as store:
        document = {
            "sha256": store.put_asset_bytes(b"original"),
            "text_sha256": store.put_asset_bytes(b"text"),
        }
        target = {"entry": "test"}
        item = {"documents": [document], "entry": "test", "target": target}
        pin = store.put_asset([item])
        selection = store.put_asset([target])
        event = {
            "phase": "review_contradictions",
            "status": "ok",
            "actor": {"session_id": "reader", "role": "falsifier"},
            "hash": digest_of("event"),
            "outputs": {"findings": pin},
            "inputs": {"review": selection},
        }
        path = root / "ledger.jsonl"
        path.write_bytes(b"fixture")
        path.chmod(0o600)
        files = {"ledger.jsonl": path}

        def include(key, suffix):
            path = root / "assets" / (key + suffix)
            path.chmod(0o600)
            files["assets/" + key + suffix] = path

        include(selection, ".json")
        stream_kit._finding_assets(store, [event], include)
        trusted = digest_of(stream_transfer.snapshot(files, deadline=until()))
        stream_transfer.export(files, destination, trusted=trusted, deadline=until(), reserve=lambda _: None)
    root.rename(tmp_path / "unavailable")
    with Store(destination, readonly=True) as disconnected:
        assert len(findings.rulings(disconnected, [event])) == 1
        assert disconnected.get_asset_bytes(document["sha256"]) == b"original"
        assert disconnected.get_asset_bytes(document["text_sha256"]) == b"text"
