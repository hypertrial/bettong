"""Private delivery must authenticate both files and never overwrite a destination."""

import hashlib
import os
import time

import pytest

from bettong import stream_delivery
from bettong.canonical import canonical_json_bytes
from bettong.errors import BettongError


@pytest.fixture
def delivery(tmp_path):
    tmp_path.chmod(0o700)
    data = b"claim_id,unit_ref\ndaily-max,a/day\n"
    manifest = {"claim": {"evidence_csv": {"sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}}}
    return tmp_path / "delivery", manifest, data


def _deliver(path, manifest, data, *, reserve=lambda _: None, deadline=None):
    return stream_delivery.deliver(
        path, manifest, data, deadline=deadline or time.monotonic() + 30, reserve=reserve
    )


def _check(path, manifest, *, deadline=None):
    return stream_delivery.check(path, manifest, deadline=deadline or time.monotonic() + 30)


def test_complete_delivery_and_identical_retry(delivery):
    path, manifest, data = delivery
    reservations = []
    _deliver(path, manifest, [data[:7], data[7:]], reserve=reservations.append)
    assert {p.name for p in path.iterdir()} == {"evidence.csv", "edition.json"}
    assert (path / "evidence.csv").read_bytes() == data
    assert (path / "edition.json").read_bytes() == canonical_json_bytes(manifest)
    assert reservations and sum(reservations) >= len(data)
    _check(path, manifest)
    _deliver(path, manifest, [data])
    _check(path, manifest)


@pytest.mark.parametrize(
    "damage", ["csv", "manifest", "missing", "extra", "symlink", "hardlink", "directory"]
)
def test_check_refuses_damaged_or_unsafe_delivery(delivery, tmp_path, damage):
    path, manifest, data = delivery
    _deliver(path, manifest, [data])
    target = path / "evidence.csv"
    if damage == "csv":
        target.write_bytes(data + b"x")
    elif damage == "manifest":
        (path / "edition.json").write_bytes(b"{}")
    elif damage == "missing":
        target.unlink()
    elif damage == "extra":
        (path / "extra").write_bytes(b"x")
    elif damage == "symlink":
        target.unlink()
        external = tmp_path / "external"
        external.write_bytes(data)
        target.symlink_to(external)
    elif damage == "hardlink":
        os.link(target, tmp_path / "linked")
    else:
        target.unlink()
        target.mkdir()
    with pytest.raises((BettongError, OSError)):
        _check(path, manifest)


@pytest.mark.parametrize("key,value", [("sha256", "0" * 64), ("bytes", 0), ("bytes", 999)])
def test_forged_csv_descriptor_is_refused(delivery, key, value):
    path, manifest, data = delivery
    manifest["claim"]["evidence_csv"][key] = value
    with pytest.raises((BettongError, OSError)):
        _deliver(path, manifest, [data])
    with pytest.raises((BettongError, OSError)):
        _check(path, manifest)


def test_existing_destination_is_never_replaced(delivery):
    path, manifest, data = delivery
    path.mkdir(mode=0o700)
    sentinel = path / "sentinel"
    sentinel.write_bytes(b"keep")
    with pytest.raises((BettongError, OSError)):
        _deliver(path, manifest, [data])
    assert sentinel.read_bytes() == b"keep"


def test_expired_deadline_refused(delivery):
    path, manifest, data = delivery
    with pytest.raises((BettongError, OSError)):
        _deliver(path, manifest, [data], deadline=time.monotonic() - 1)
    with pytest.raises((BettongError, OSError)):
        _check(path, manifest, deadline=time.monotonic() - 1)


def test_reservation_denial_does_not_publish(delivery):
    path, manifest, data = delivery

    def deny(_):
        raise OSError("reservation denied")

    with pytest.raises((BettongError, OSError)):
        _deliver(path, manifest, [data], reserve=deny)
    with pytest.raises((BettongError, OSError)):
        _check(path, manifest)


def test_interrupted_source_cannot_produce_valid_delivery(delivery):
    path, manifest, data = delivery

    def interrupted():
        yield data[:5]
        raise RuntimeError("source interrupted")

    with pytest.raises((BettongError, OSError, RuntimeError)):
        _deliver(path, manifest, interrupted())
    with pytest.raises((BettongError, OSError)):
        _check(path, manifest)


def test_short_writes_are_completed(delivery, monkeypatch):
    path, manifest, data = delivery
    real_fdopen = os.fdopen
    writes = []

    class ShortWriter:
        def __init__(self, wrapped):
            self.wrapped = wrapped

        def write(self, value):
            writes.append(len(value))
            return self.wrapped.write(value[:2])

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

    def fdopen(fd, mode, *args, **kwargs):
        wrapped = real_fdopen(fd, mode, *args, **kwargs)
        return ShortWriter(wrapped) if mode == "wb" and kwargs.get("buffering") == 0 else wrapped

    monkeypatch.setattr(stream_delivery.os, "fdopen", fdopen)
    _deliver(path, manifest, [data])
    assert len(writes) > 1
    assert (path / "evidence.csv").read_bytes() == data
    _check(path, manifest)


def test_fifo_and_insecure_parent_refused(delivery):
    path, manifest, data = delivery
    _deliver(path, manifest, [data])
    (path / "evidence.csv").unlink()
    os.mkfifo(path / "evidence.csv")
    with pytest.raises((BettongError, OSError)):
        _check(path, manifest)
    path.parent.chmod(0o755)
    with pytest.raises((BettongError, OSError)):
        _deliver(path.parent / "another", manifest, [data])


@pytest.mark.parametrize("overhead,accepted", [(16 * 1024 * 1024, True), (40 * 1024 * 1024, False)])
def test_transient_allocation_is_reserved_and_enforced(delivery, monkeypatch, overhead, accepted):
    import stat

    path, manifest, data = delivery
    real_blocks = stream_delivery.stream_transfer._blocks
    real_fdopen = os.fdopen
    real_open = os.open
    reserved = []
    written = []

    class ObservedWriter:
        def __init__(self, wrapped):
            self.wrapped = wrapped

        def write(self, value):
            result = self.wrapped.write(value)
            written.append(True)
            return result

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

    def fdopen(fd, mode, *args, **kwargs):
        wrapped = real_fdopen(fd, mode, *args, **kwargs)
        if mode == "wb" and kwargs.get("buffering") == 0:
            assert reserved and reserved[0] >= len(data) + 32 * 1024 * 1024
            return ObservedWriter(wrapped)
        return wrapped

    def checked_open(file, flags, *args, **kwargs):
        if os.fspath(file).endswith("evidence.csv") and flags & os.O_CREAT:
            assert reserved and reserved[0] >= len(data) + 32 * 1024 * 1024
        return real_open(file, flags, *args, **kwargs)

    def blocks(info):
        extra = overhead if written and stat.S_ISREG(info.st_mode) else 0
        return real_blocks(info) + extra

    monkeypatch.setattr(stream_delivery.os, "fdopen", fdopen)
    monkeypatch.setattr(stream_delivery.os, "open", checked_open)
    monkeypatch.setattr(stream_delivery.stream_transfer, "_blocks", blocks)
    if accepted:
        _deliver(path, manifest, [data], reserve=reserved.append)
        assert path.is_dir() and written
    else:
        with pytest.raises((BettongError, OSError)):
            _deliver(path, manifest, [data], reserve=reserved.append)
        assert written and not path.exists()
        assert not list(path.parent.glob(".bettong-delivery-*"))


def test_ftruncate_failure_cleans_staging_without_publication(delivery, monkeypatch):
    path, manifest, data = delivery
    reserved = []
    calls = []

    def fail(fd, size):
        calls.append(size)
        raise OSError("preallocation failed")

    monkeypatch.setattr(stream_delivery.os, "ftruncate", fail)
    with pytest.raises((BettongError, OSError)):
        _deliver(path, manifest, [data], reserve=reserved.append)
    assert calls == [len(data)] and reserved
    assert not path.exists()
    assert not list(path.parent.glob(".bettong-delivery-*"))


@pytest.mark.parametrize("failure", ["ENOSPC", "EDQUOT", "EIO"])
def test_replacement_disk_exhaustion_is_retryable_only_for_capacity_failures(delivery, monkeypatch, failure):
    import errno

    from bettong import stream_replacement
    from bettong.errors import PolicyDeniedError

    path, manifest, content = delivery
    manifest["claim"]["csv_delivery"] = "on-demand-v1"
    admitted = []

    def fail(fd):
        raise OSError(getattr(errno, failure), "staging failed")

    with monkeypatch.context() as context:
        context.setattr(os, "fsync", fail)
        expected = OSError if failure == "EIO" else PolicyDeniedError
        with pytest.raises(expected) as caught, stream_replacement._delivery_space():
            _deliver(path, manifest, [content], reserve=admitted.append)
        if failure != "EIO":
            assert caught.value.retryable and caught.value.code == "store_cap_exceeded"
    assert not list(path.parent.iterdir())
    with stream_replacement._delivery_space():
        _deliver(path, manifest, [content], reserve=admitted.append)
    assert len(admitted) == 2 and admitted[0] == admitted[1]
    _check(path, manifest)
