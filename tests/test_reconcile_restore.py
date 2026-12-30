"""Controls for authenticated, idempotent restoration of relocated evidence."""

import hashlib
import os
import time
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace

import pytest

from bettong.canonical import verify_seal
from bettong.errors import BettongError
from bettong.reconcile_restore import Destination, Entry, restore


def digest(blob):
    return hashlib.sha256(blob).hexdigest()


class Journal:
    def __init__(self):
        self.state = {"head": None, "reviews": {"retained": "unchanged"}, "sentinel": [1, 2]}
        self.loads = 0
        self.commits = 0
        self.crash = None

    @contextmanager
    def transaction(self):
        yield self

    def load(self):
        self.loads += 1
        return deepcopy(self.state)

    def commit(self, state):
        if self.crash == "before":
            self.crash = None
            raise KeyboardInterrupt
        self.state = deepcopy(state)
        self.commits += 1
        if self.crash == "after":
            self.crash = None
            raise KeyboardInterrupt


class Host:
    def __init__(self, root):
        root.mkdir(mode=0o700)
        self.root = root
        self.original = b"provider evidence\n"
        self.asset = b"retained finding\n"
        self.original_path = root / "source"
        self.asset_path = root / "finding"
        for path, content in ((self.original_path, self.original), (self.asset_path, self.asset)):
            path.write_bytes(content)
            path.chmod(0o600)
        self.destination = Destination(
            root=root,
            originals=(Entry("source", digest(self.original), len(self.original)),),
            assets=(Entry("finding", digest(self.asset), len(self.asset)),),
            case="case-one",
            assignment="1" * 64,
            execution="2" * 64,
            handoff="3" * 64,
            review="4" * 64,
            installation="5" * 64,
            grant="6" * 64,
        )
        self.journal = Journal()
        self.auth_calls = 0
        self.deny = False
        self.change_at = None

    def authorize(self):
        self.auth_calls += 1
        if self.deny:
            raise PermissionError("denied")
        if self.auth_calls == self.change_at:
            return replace(self.destination, grant="7" * 64)
        return self.destination

    def call(self, deadline=None):
        return restore(
            authorize=self.authorize,
            journal=self.journal.transaction,
            deadline=time.monotonic() + 30 if deadline is None else deadline,
        )


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path / "private")


def test_restore_seals_receipt_and_retry_preserves_unrelated_state(host):
    original = deepcopy(host.journal.state)
    receipt = host.call()
    assert receipt["schema"] == "bettong.restore/1"
    assert verify_seal(receipt)
    assert host.journal.commits == 1
    assert host.journal.state["reviews"] == original["reviews"]
    assert host.journal.state["sentinel"] == original["sentinel"]
    after = deepcopy(host.journal.state)
    auth_before = host.auth_calls
    assert host.call() == receipt
    assert host.auth_calls > auth_before
    assert host.journal.commits == 1
    assert host.journal.state == after


@pytest.mark.parametrize("target", ["original_path", "asset_path"])
def test_missing_or_changed_bytes_are_refused_without_commit(host, target):
    path = getattr(host, target)
    path.unlink()
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.commits == 0
    path.write_bytes(b"substituted bytes")
    path.chmod(0o600)
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.commits == 0


def test_extra_file_is_refused(host):
    extra = host.root / "unlisted"
    extra.write_bytes(b"extra")
    extra.chmod(0o600)
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.commits == 0


@pytest.mark.parametrize("link", ["symbolic", "hard"])
def test_linked_evidence_is_refused(host, tmp_path, link):
    target = tmp_path / "elsewhere"
    target.write_bytes(host.original)
    target.chmod(0o600)
    host.original_path.unlink()
    if link == "symbolic":
        host.original_path.symlink_to(target)
    else:
        os.link(target, host.original_path)
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.commits == 0


@pytest.mark.parametrize("target,mode", [("root", 0o755), ("original_path", 0o644), ("asset_path", 0o644)])
def test_nonprivate_evidence_or_directory_is_refused(host, target, mode):
    getattr(host, target).chmod(mode)
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.commits == 0


def test_denied_authority_does_not_read_journal_or_disclose_state(host):
    host.deny = True
    host.original_path.unlink()
    with pytest.raises(BettongError) as error:
        host.call()
    assert error.value.code == "host_denied"
    assert host.journal.loads == host.journal.commits == 0


def test_revocation_prevents_retry_even_after_saved_receipt(host):
    host.call()
    before = deepcopy(host.journal.state)
    host.deny = True
    with pytest.raises(BettongError) as error:
        host.call()
    assert error.value.code == "host_denied"
    assert host.journal.state == before
    assert host.journal.commits == 1


def test_grant_change_during_operation_never_discloses_receipt(host):
    host.change_at = 2
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.commits == 0


def test_expired_deadline_refuses_without_commit(host):
    with pytest.raises(BettongError):
        host.call(deadline=time.monotonic() - 1)
    assert host.journal.commits == 0


@pytest.mark.parametrize("moment", ["before", "after"])
def test_interrupted_commit_recovers_with_a_single_committed_receipt(host, moment):
    host.journal.crash = moment
    with pytest.raises(KeyboardInterrupt):
        host.call()
    first = deepcopy(host.journal.state)
    count = host.journal.commits
    receipt = host.call()
    assert verify_seal(receipt)
    assert host.journal.commits == 1
    if moment == "after":
        assert count == 1
        assert host.journal.state == first
    else:
        assert count == 0
    assert host.journal.state["reviews"] == {"retained": "unchanged"}


def test_replaced_evidence_after_restore_does_not_pass_retry(host):
    host.call()
    before = deepcopy(host.journal.state)
    host.original_path.write_bytes(b"changed after first restore")
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.state == before
    assert host.journal.commits == 1


def test_replaced_inode_with_same_bytes_needs_fresh_destination_grant(host, tmp_path):
    first = host.call()
    prior = deepcopy(host.journal.state)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(host.original)
    replacement.chmod(0o600)
    os.replace(replacement, host.original_path)
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.state == prior
    host.destination = replace(host.destination, grant="7" * 64)
    second = host.call()
    assert verify_seal(second)
    assert second["digest"] != first["digest"]
    assert second["body"]["identities"] != first["body"]["identities"]
    assert host.journal.commits == 2


@pytest.mark.parametrize("alter", ["duplicate", "traversal", "wrong_size", "wrong_hash", "empty"])
def test_invalid_external_inventory_is_refused(host, alter):
    entry = host.destination.originals[0]
    if alter == "duplicate":
        values = (entry, entry)
    elif alter == "traversal":
        values = (replace(entry, name="../source"),)
    elif alter == "wrong_size":
        values = (replace(entry, size=entry.size + 1),)
    elif alter == "wrong_hash":
        values = (replace(entry, sha256="a" * 64),)
    else:
        values = ()
    host.destination = replace(host.destination, originals=values)
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.commits == 0


def test_changed_grant_at_disclosure_requires_fresh_authorization(host):
    host.change_at = 5
    with pytest.raises(BettongError) as error:
        host.call()
    assert error.value.code == "host_denied"
    assert host.journal.commits == 1
    committed = deepcopy(host.journal.state)
    host.change_at = None
    receipt = host.call()
    assert verify_seal(receipt)
    assert host.journal.state == committed
    assert host.journal.commits == 1


def test_recorded_identities_are_freshly_measured(host):
    receipt = host.call()
    event = host.journal.state["restores"][host.destination.grant]
    assert event["receipt"] == receipt
    for name in ("source", "finding"):
        info = (host.root / name).stat()
        assert event["identities"][name] == [
            str(info.st_dev),
            str(info.st_ino),
            str(info.st_size),
            str(info.st_mtime_ns),
            str(info.st_ctime_ns),
        ]


def test_tampered_saved_event_is_rejected_on_retry(host):
    host.call()
    host.journal.state["restores"][host.destination.grant]["identities"]["source"][1] = "123"
    tampered = deepcopy(host.journal.state)
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.state == tampered
    assert host.journal.commits == 1


def test_two_manifest_kinds_cannot_reuse_one_name(host):
    host.destination = replace(host.destination, assets=host.destination.originals)
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.commits == 0


@pytest.mark.parametrize(("change_at", "commits"), [(4, 0), (5, 1)])
def test_replacement_during_live_check_blocks_disclosure(host, change_at, commits):
    original = host.authorize

    def replace_asset():
        authority = original()
        if host.auth_calls == change_at:
            host.asset_path.write_bytes(b"x" * len(host.asset))
        return authority

    host.authorize = replace_asset
    with pytest.raises(BettongError):
        host.call()
    assert host.journal.commits == commits
    with pytest.raises(BettongError):
        host.call()
