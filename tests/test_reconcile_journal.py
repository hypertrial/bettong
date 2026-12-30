"""Synthetic external head and immutable preparation snapshot tests."""

from contextlib import contextmanager

import pytest

from bettong.errors import BettongError
from bettong.reconcile_journal import PreparationJournal


class Anchor:
    def __init__(self):
        self.head = None
        self.crash = None

    def current(self):
        return self.head

    def advance(self, prior, successor):
        assert prior == self.head
        if self.crash == "before":
            self.crash = None
            raise RuntimeError("interrupted")
        self.head = successor
        if self.crash == "after":
            self.crash = None
            raise RuntimeError("interrupted")

    @contextmanager
    def authority(self):
        yield self


def journal(tmp_path):
    root = tmp_path.resolve() / "snapshots"
    root.mkdir(mode=0o700)
    anchor = Anchor()
    return PreparationJournal(root, "assignment", anchor.authority), anchor


def load(store):
    with store.transaction() as tx:
        return tx.load()


def write(store, value):
    with store.transaction() as tx:
        state = tx.load()
        state["marker"] = value
        tx.commit(state)


def denied(callback):
    with pytest.raises(BettongError) as error:
        callback()
    assert error.value.code == "host_denied"


def test_initialize_roundtrip_and_reject_second_initialization(tmp_path):
    store, anchor = journal(tmp_path)
    store.initialize()
    initial = anchor.head
    assert load(store)["assignment"] == "assignment"
    write(store, "persisted")
    assert anchor.head != initial
    assert load(store)["marker"] == "persisted"
    assert (store.root / initial).is_file()
    denied(store.initialize)


@pytest.mark.parametrize("crash", ["before", "after"])
def test_restart_uses_external_head_after_interrupted_advance(tmp_path, crash):
    store, anchor = journal(tmp_path)
    store.initialize()
    old = anchor.head
    anchor.crash = crash
    with pytest.raises(RuntimeError):
        write(store, "next")
    if crash == "before":
        assert anchor.head == old
        assert "marker" not in load(store)
        write(store, "next")
    else:
        assert anchor.head != old
    assert load(store)["marker"] == "next"


def test_corrupt_snapshot_and_invalid_head_are_denied(tmp_path):
    store, anchor = journal(tmp_path)
    store.initialize()
    original = anchor.head
    path = store.root / original
    path.write_bytes(b"corrupt")
    denied(lambda: load(store))
    anchor.head = "not-a-digest"
    denied(lambda: load(store))


def test_private_permissions_required_for_directory_and_snapshot(tmp_path):
    store, anchor = journal(tmp_path)
    store.initialize()
    snapshot = store.root / anchor.head
    snapshot.chmod(0o644)
    denied(lambda: load(store))
    snapshot.chmod(0o600)
    store.root.chmod(0o755)
    denied(lambda: load(store))


def test_wrong_assignment_and_stale_anchor_refused(tmp_path):
    store, anchor = journal(tmp_path)
    store.initialize()
    stale = anchor.head
    write(store, "next")
    other = PreparationJournal(store.root, "other-assignment", anchor.authority)
    denied(lambda: load(other))
    with store.transaction() as tx:
        state = tx.load()
        anchor.head = stale
        with pytest.raises(AssertionError):
            tx.commit(state)


def test_preparation_commit_and_retry_survive_journal_reconstruction(tmp_path):
    from test_reconcile_preparation import Host

    host = Host()
    store, anchor = journal(tmp_path)
    store.initialize()
    host.journal.transaction = store.transaction
    request = host.request("operator")
    receipt = host.instance().commit("operator", request)
    reopened = PreparationJournal(store.root, "assignment", anchor.authority)
    host.journal.transaction = reopened.transaction
    assert host.instance().commit("operator", request) == receipt
    assert len(load(reopened)["receipts"]) == 1


def test_supersede_preserves_exposures_and_closes_old_assignment(tmp_path):
    store, anchor = journal(tmp_path)
    store.initialize()
    event = {"principal": "operator", "source": "stable-source", "member": "old-name", "prior": None}
    with store.transaction() as tx:
        state = tx.load()
        state["exposures"].append(event)
        tx.commit(state)
    predecessor = anchor.head
    successor = PreparationJournal(store.root, "new-assignment", anchor.authority)
    successor.supersede("assignment", predecessor)
    assert successor.previously_exposed("operator", "stable-source")
    assert not successor.previously_exposed("operator", "another-source")
    assert load(successor)["exposures"] == [event]
    denied(lambda: load(store))
    with successor.transaction() as tx:
        state = tx.load()
        state["exposures"] = []
        denied(lambda: tx.commit(state))
    denied(lambda: successor.supersede("assignment", predecessor))


def test_authorization_can_check_exposure_with_nonreentrant_anchor(tmp_path):
    import threading

    from test_reconcile_preparation import Host

    host = Host()
    store, anchor = journal(tmp_path)
    lock = threading.Lock()

    @contextmanager
    def authority():
        if not lock.acquire(blocking=False):
            raise RuntimeError("anchor reentered")
        try:
            yield anchor
        finally:
            lock.release()

    store = PreparationJournal(store.root, "assignment", authority)
    store.initialize()
    host.journal.transaction = store.transaction
    original_authorize = host.authorize

    def authorize(operation, role, member):
        assert not store.previously_exposed("operator", "stable-source")
        return original_authorize(operation, role, member)

    host.authorize = authorize
    request = host.request("operator")
    receipt = host.instance().commit("operator", request)
    assert host.instance().commit("operator", request) == receipt
