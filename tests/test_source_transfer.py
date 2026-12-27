"""Tiny isolated tests for authenticated source transport."""

import hashlib
import json
import os
import stat
import time
from contextlib import contextmanager

import pytest

from bettong import source_transfer
from bettong.errors import BettongError


def sha(data):
    return hashlib.sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


@pytest.fixture
def delivery(tmp_path):
    tmp_path.chmod(0o700)
    files = {}
    for i, contents in enumerate((b"source one\n", b"source two\n")):
        path = tmp_path / f"input{i}"
        path.write_bytes(contents)
        path.chmod(0o644)  # retained original may be readable; exported copy is private
        files[sha(contents)] = path
    manifest = canonical(
        {
            "schema": "bettong.sources/1",
            "investigation": "widget-study",
            "retrieval": "a" * 64,
            "objects": {key: path.stat().st_size for key, path in files.items()},
        }
    )
    return files, manifest, sha(manifest), tmp_path / "delivery"


def export(
    case,
    *,
    files=None,
    manifest=None,
    trusted=None,
    reserve=lambda _: None,
    deadline=None,
):
    original, raw, pin, dest = case
    return source_transfer.export_sources(
        original if files is None else files,
        raw if manifest is None else manifest,
        pin if trusted is None else trusted,
        dest,
        deadline=time.monotonic() + 10 if deadline is None else deadline,
        reserve=reserve,
    )


def test_exact_export_and_verified_retry(delivery):
    files, manifest, trusted, dest = delivery
    reservations = []
    allocated = export(delivery, reserve=reservations.append)
    assert type(allocated) is int and allocated > 0 and reservations and reservations[0] >= allocated
    assert stat.S_IMODE(dest.stat().st_mode) == 0o700
    assert {p.name for p in dest.iterdir()} == {*files, "manifest.json"}
    assert (dest / "manifest.json").read_bytes() == manifest
    for name, source in files.items():
        target = dest / name
        assert target.read_bytes() == source.read_bytes()
        assert stat.S_IMODE(target.stat().st_mode) == 0o600
        assert not os.path.samestat(target.stat(), source.stat())
    assert stat.S_IMODE((dest / "manifest.json").stat().st_mode) == 0o600
    assert isinstance(
        source_transfer.verify_sources(dest, trusted, deadline=time.monotonic() + 10),
        dict,
    )
    export(delivery, reserve=lambda _: pytest.fail("identical retry should not reserve"))


def test_reservation_denial_happens_before_destination_write(delivery):
    def deny(amount):
        assert amount > 0
        raise RuntimeError("no reservation")

    with pytest.raises(RuntimeError, match="no reservation"):
        export(delivery, reserve=deny)
    assert not delivery[3].exists()


@pytest.mark.parametrize(
    "fault",
    ["wrong_pin", "noncanonical", "missing", "extra", "zero", "bad_name", "expired"],
)
def test_invalid_manifest_or_input_set_refused(delivery, fault):
    files, raw, _trusted, dest = delivery
    kwargs = {}
    if fault == "wrong_pin":
        kwargs["trusted"] = "0" * 64
    elif fault == "noncanonical":
        kwargs.update(manifest=raw + b"\n", trusted=sha(raw + b"\n"))
    elif fault == "missing":
        kwargs["files"] = dict(list(files.items())[:-1])
    elif fault == "extra":
        kwargs["files"] = {**files, "b" * 64: next(iter(files.values()))}
    elif fault in ("zero", "bad_name"):
        obj = json.loads(raw)
        key = next(iter(obj["objects"]))
        if fault == "zero":
            obj["objects"][key] = 0
        else:
            obj["objects"]["NOT-A-DIGEST"] = obj["objects"].pop(key)
        new = canonical(obj)
        kwargs.update(manifest=new, trusted=sha(new))
    else:
        kwargs["deadline"] = time.monotonic() - 1
    with pytest.raises((BettongError, ValueError, OSError, TimeoutError)):
        export(delivery, **kwargs)
    assert not dest.exists()


@pytest.mark.parametrize("fault", ["short", "trailing", "substitution", "symlink", "hardlink"])
def test_source_tampering_and_aliases_refused(delivery, fault):
    files, _, _, dest = delivery
    source = next(iter(files.values()))
    data = source.read_bytes()
    if fault == "short":
        source.write_bytes(data[:-1])
    elif fault == "trailing":
        source.write_bytes(data + b"x")
    elif fault == "substitution":
        source.write_bytes(b"X" * len(data))
    elif fault == "symlink":
        backup = source.with_suffix(".backup")
        source.rename(backup)
        source.symlink_to(backup)
    else:
        os.link(source, source.with_suffix(".alias"))
    with pytest.raises((BettongError, ValueError, OSError)):
        export(delivery)
    assert not dest.exists()


def test_changed_delivery_is_never_overwritten(delivery):
    export(delivery)
    files, _, trusted, dest = delivery
    path = dest / next(iter(files))
    path.write_bytes(b"tampered")
    with pytest.raises((BettongError, ValueError, OSError)):
        source_transfer.verify_sources(dest, trusted, deadline=time.monotonic() + 10)
    with pytest.raises((BettongError, ValueError, OSError)):
        export(delivery)
    assert path.read_bytes() == b"tampered"


def test_interruption_after_reservation_does_not_publish(delivery):
    files, _, _, dest = delivery

    def corrupt_after_reservation(amount):
        assert amount > 0
        next(iter(files.values())).write_bytes(b"changed")

    with pytest.raises((BettongError, ValueError, OSError)):
        export(delivery, reserve=corrupt_after_reservation)
    assert not dest.exists()


def test_interrupted_publication_retains_private_stage_and_never_accepts(delivery, monkeypatch):
    def interrupted(*args, **kwargs):
        raise OSError("publication interrupted")

    monkeypatch.setattr(source_transfer, "_publish", interrupted)
    with pytest.raises(OSError, match="publication interrupted"):
        export(delivery)
    dest = delivery[3]
    assert not dest.exists()
    stages = list(dest.parent.glob(".sources-*"))
    assert len(stages) == 1
    assert stat.S_IMODE(stages[0].stat().st_mode) == 0o700
    assert isinstance(
        source_transfer.verify_sources(stages[0], delivery[2], deadline=time.monotonic() + 10),
        dict,
    )


@pytest.mark.parametrize("overlap", ["all", "one"])
def test_retry_refuses_self_copy_and_partial_overlap(delivery, overlap):
    export(delivery)
    files, _, _, dest = delivery
    keys = list(files)
    overlapping = dict(files)
    for key in keys if overlap == "all" else keys[:1]:
        overlapping[key] = dest / key
    with pytest.raises((BettongError, ValueError, OSError)):
        export(delivery, files=overlapping)
    assert isinstance(
        source_transfer.verify_sources(dest, delivery[2], deadline=time.monotonic() + 10),
        dict,
    )


def test_retry_syncs_parent_after_interrupted_publication(delivery, monkeypatch):
    dest = delivery[3]
    parent_stat = dest.parent.stat()
    original = os.fsync
    interrupted = []
    synced = []

    def fsync(fd):
        info = os.fstat(fd)
        if os.path.samestat(info, parent_stat) and dest.exists():
            synced.append(True)
            if not interrupted:
                interrupted.append(True)
                raise OSError("parent sync interrupted")
        return original(fd)

    monkeypatch.setattr(source_transfer.os, "fsync", fsync)
    with pytest.raises(OSError, match="parent sync interrupted"):
        export(delivery)
    assert dest.is_dir()
    synced.clear()
    export(delivery, reserve=lambda _: pytest.fail("valid retry must not reserve again"))
    assert synced, "successful retry must sync the parent directory"


def test_returned_allocation_matches_final_verified_tree(delivery):
    charged = export(delivery)
    dest = delivery[3]
    actual = dest.stat().st_blocks * 512 + sum(path.stat().st_blocks * 512 for path in dest.iterdir())
    assert charged == actual


def test_active_allocation_growth_exceeding_reservation_refused(delivery, monkeypatch):
    original = source_transfer._blocks
    observed = []

    def inflated(info):
        if stat.S_ISREG(info.st_mode):
            observed.append(True)
            return 10**12
        return original(info)

    monkeypatch.setattr(source_transfer, "_blocks", inflated)
    with pytest.raises((BettongError, ValueError, OSError)):
        export(delivery)
    assert observed and not delivery[3].exists()


def test_changed_allocation_after_final_verification_is_not_undercharged(delivery, monkeypatch):
    original_verify = source_transfer._verified
    original_blocks = source_transfer._blocks
    final_verified = []

    @contextmanager
    def verify(path, *args, **kwargs):
        with original_verify(path, *args, **kwargs) as result:
            if path == delivery[3]:
                final_verified.append(True)
            yield result

    def changed_blocks(info):
        base = original_blocks(info)
        return base + 4096 if final_verified and stat.S_ISREG(info.st_mode) else base

    monkeypatch.setattr(source_transfer, "_verified", verify)
    monkeypatch.setattr(source_transfer, "_blocks", changed_blocks)
    with pytest.raises((BettongError, ValueError, OSError)):
        export(delivery)
    assert final_verified == [True]


@pytest.mark.parametrize("retry", [False, True])
def test_same_size_overwrite_after_digest_refuses_success(delivery, monkeypatch, retry):
    if retry:
        export(delivery)
    target = delivery[3] / next(iter(delivery[0]))
    original = source_transfer._verified
    changed = []

    @contextmanager
    def damaged(path, *args, **kwargs):
        with original(path, *args, **kwargs) as verified:
            if path == delivery[3]:
                target.write_bytes(b"X" * target.stat().st_size)
                changed.append(True)
            yield verified

    monkeypatch.setattr(source_transfer, "_verified", damaged)
    with pytest.raises((BettongError, ValueError, OSError)):
        export(delivery)
    assert changed


def test_retry_reads_held_directory_when_ancestor_changes(delivery, monkeypatch):
    import shutil

    files, manifest, trusted, root = delivery
    nested = root.parent / "private"
    nested.mkdir(mode=0o700)
    case = files, manifest, trusted, nested / "kit"
    export(case)
    replacement = root.parent / "alternative"
    shutil.copytree(nested, replacement)
    name = next(iter(files))
    victim = nested / "kit" / name
    victim.write_bytes(b"X" * victim.stat().st_size)
    backup = root.parent / "backup"
    original_open = os.open
    changed = []
    opened = []

    def swapped(path, flags, *args, **kwargs):
        fd = original_open(path, flags, *args, **kwargs)
        if path == case[3] and flags & os.O_DIRECTORY and not changed:
            changed.append(fd)
            nested.rename(backup)
            replacement.rename(nested)
        elif changed and path == name and not opened:
            opened.append(os.fstat(fd))
            nested.rename(replacement)
            backup.rename(nested)
        return fd

    monkeypatch.setattr(source_transfer.os, "open", swapped)
    with pytest.raises((BettongError, ValueError, OSError)):
        export(case)
    assert changed and len(opened) == 1
    assert os.path.samestat(opened[0], victim.stat())
