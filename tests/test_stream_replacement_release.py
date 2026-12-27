"""Committed replacement deliveries must survive retries without losing their predecessor."""

import hashlib
import time
from copy import deepcopy

import pytest

from bettong import stream_delivery, stream_edition, stream_replacement_release
from bettong.canonical import canonical_json_bytes, digest_of
from bettong.errors import BettongError


def until():
    return time.monotonic() + 30


@pytest.fixture
def release_case(tmp_path):
    prior_claim = "a" * 64
    prior = {
        "status": "promoted",
        "claim_digest": prior_claim,
        "claim": {
            "csv_delivery": "on-demand-v1",
            "evidence_csv": {"sha256": hashlib.sha256(b"").hexdigest(), "bytes": 0},
        },
    }
    previous = digest_of(prior)
    edition = {
        "schema": "bettong.hourly-corrected-edition/1",
        "status": "promoted",
        "bindings": {"supersedes": previous},
        "claim": {
            "supersedes": prior_claim,
            "csv_delivery": "on-demand-v1",
            "evidence_csv": {"sha256": hashlib.sha256(b"").hexdigest(), "bytes": 0},
        },
        "claim_digest": "d" * 64,
    }
    new = digest_of(edition)
    destination = tmp_path / "new"
    old_path = tmp_path / "old"
    stage = stream_edition._staging(destination, new)
    stream_delivery.deliver(old_path, prior, [], deadline=until(), reserve=lambda _: None)
    stream_delivery.deliver(stage, edition, [], deadline=until(), reserve=lambda _: None)
    outputs = {
        "edition": new,
        "claim": edition["claim_digest"],
        "destination": stream_edition._destination(destination),
    }

    class Store:
        root = tmp_path / "store"
        pointer = previous
        assets = {previous: prior, new: edition}

        def require_writer(self):
            pass

        def get_asset(self, key):
            return self.assets[key]

        def get_pointer(self, key):
            return self.pointer if key == "stream_latest" else None

        def set_pointer(self, key, value, validate):
            assert key == "stream_latest" and validate(self.assets[value])
            self.pointer = value

    store = Store()
    store.root.mkdir(mode=0o700)
    return (
        store,
        destination,
        edition,
        outputs,
        previous,
        old_path,
        stream_edition._destination(old_path),
        stage,
    )


def call(case):
    store, destination, edition, outputs, previous, old_path, old_dest, _ = case
    return stream_replacement_release.release(
        store,
        destination,
        edition,
        outputs,
        until(),
        previous=previous,
        previous_delivery=old_path,
        previous_destination=old_dest,
    )


def test_success_and_retry_verify_both_deliveries(release_case):
    store, destination, edition, outputs, _, old_path, _, stage = release_case
    call(release_case)
    assert store.pointer == outputs["edition"] and destination.is_dir() and not stage.exists()
    stream_delivery.check(destination, edition, deadline=until())
    assert old_path.is_dir()
    call(release_case)
    assert store.pointer == outputs["edition"]


def test_recovery_after_directory_published_before_pointer(release_case):
    store, destination, _, outputs, previous, _, _, stage = release_case
    stage.rename(destination)
    assert store.pointer == previous
    call(release_case)
    assert store.pointer == outputs["edition"]


@pytest.mark.parametrize("value", [None, "f" * 64])
def test_missing_or_unrelated_pointer_never_publishes(release_case, value):
    store, destination, _, _, _, _, _, stage = release_case
    store.pointer = value
    with pytest.raises(BettongError):
        call(release_case)
    assert store.pointer == value and stage.is_dir() and not destination.exists()


def test_damaged_prior_delivery_refuses_replacement(release_case):
    store, destination, _, _, previous, old_path, _, stage = release_case
    (old_path / "edition.json").write_bytes(b"tampered")
    with pytest.raises(BettongError):
        call(release_case)
    assert store.pointer == previous and stage.is_dir() and not destination.exists()


@pytest.mark.parametrize(
    "fault",
    ["previous_binding", "claim_binding", "output_claim", "prior_destination", "status", "schema", "csv"],
)
def test_substituted_bindings_refuse(release_case, fault):
    store, destination, edition, outputs, previous, old_path, old_dest, stage = release_case
    changed = deepcopy(edition)
    outputs = dict(outputs)
    if fault == "previous_binding":
        changed["bindings"]["supersedes"] = "f" * 64
    elif fault == "claim_binding":
        changed["claim"]["supersedes"] = "f" * 64
    elif fault == "output_claim":
        outputs["claim"] = "f" * 64
    elif fault == "prior_destination":
        old_dest = "f" * 64
    elif fault == "csv":
        changed["claim"]["csv_delivery"] = "other"
    else:
        changed[fault] = "other"
    # Make the changed edition internally content-addressed so only the tested invariant is wrong.
    if changed != edition:
        outputs["edition"] = digest_of(changed)
        store.assets[outputs["edition"]] = changed
        changed_stage = stream_edition._staging(destination, outputs["edition"])
        changed_stage.mkdir(mode=0o700)
        (changed_stage / "edition.json").write_bytes(canonical_json_bytes(changed))
        (changed_stage / "edition.json").chmod(0o600)
    with pytest.raises(BettongError):
        stream_replacement_release.release(
            store,
            destination,
            changed,
            outputs,
            until(),
            previous=previous,
            previous_delivery=old_path,
            previous_destination=old_dest,
        )
    assert store.pointer == previous and stage.is_dir() and not destination.exists()


def test_pointer_changed_during_delivery_check_is_not_overwritten(release_case, monkeypatch):
    store, destination, _, _, _, old_path, _, stage = release_case
    original = stream_delivery.check
    calls = 0

    def race(path, manifest, *, deadline):
        nonlocal calls
        original(path, manifest, deadline=deadline)
        if path == old_path:
            calls += 1
            if calls == 1:
                store.pointer = "f" * 64

    monkeypatch.setattr(stream_delivery, "check", race)
    with pytest.raises(BettongError):
        call(release_case)
    assert store.pointer == "f" * 64 and stage.is_dir() and not destination.exists()


def test_prior_damaged_after_initial_check_blocks_pointer_swap(release_case, monkeypatch):
    store, destination, _, _, previous, old_path, _, _ = release_case
    original = stream_delivery.check

    def damage(path, manifest, *, deadline):
        original(path, manifest, deadline=deadline)
        if path == destination:
            (old_path / "edition.json").write_bytes(b"changed")

    monkeypatch.setattr(stream_delivery, "check", damage)
    with pytest.raises(BettongError):
        call(release_case)
    assert store.pointer == previous
