import hashlib
import io
import os
import time
from pathlib import Path

import pytest

from bettong import stream_transfer as transfer
from bettong.canonical import digest_of
from bettong.errors import ValidationError


def files_at(root: Path) -> dict[str, Path]:
    root.mkdir(mode=0o700)
    files = {}
    for category, content in (("ledger", b"ledger"), ("assets", b"asset"), ("raw", b"raw")):
        sha = hashlib.sha256(content).hexdigest()
        name = "ledger.jsonl" if category == "ledger" else f"{category}/{sha}"
        if category == "assets":
            name += ".json"
        path = root / category
        path.write_bytes(content)
        path.chmod(0o600)
        files[name] = path
    return files


def deadline() -> float:
    return time.monotonic() + 30


def test_export_verify_and_tamper(tmp_path: Path) -> None:
    files = files_at(tmp_path / "sources")
    inventory = transfer.snapshot(files, deadline=deadline())
    trusted = digest_of(inventory)
    reservations = []
    dest = tmp_path / "kit"
    transfer.export(files, dest, trusted=trusted, deadline=deadline(), reserve=reservations.append)
    assert transfer.verify(dest, trusted=trusted, deadline=deadline()) == inventory
    assert reservations == [4096 * 3 + 65536 * 3 + 1048576]
    (dest / "ledger.jsonl").write_bytes(b"tampered")
    with pytest.raises(ValidationError):
        transfer.verify(dest, trusted=trusted, deadline=deadline())


def test_unlisted_nonprivate_and_bad_hash_rejected(tmp_path: Path) -> None:
    files = files_at(tmp_path / "sources")
    trusted = digest_of(transfer.snapshot(files, deadline=deadline()))
    dest = tmp_path / "kit"
    transfer.export(files, dest, trusted=trusted, deadline=deadline(), reserve=lambda _: None)
    (dest / "unexpected").write_bytes(b"x")
    with pytest.raises(ValidationError):
        transfer.verify(dest, trusted=trusted, deadline=deadline())
    (dest / "unexpected").unlink()
    (dest / "raw").chmod(0o755)
    with pytest.raises(ValidationError):
        transfer.verify(dest, trusted=trusted, deadline=deadline())
    bad = dict(files)
    raw = next(name for name in bad if name.startswith("raw/"))
    bad["raw/" + "0" * 64] = bad.pop(raw)
    with pytest.raises(ValidationError):
        transfer.snapshot(bad, deadline=deadline())


def test_links_traversal_and_deadline_rejected(tmp_path: Path) -> None:
    files = files_at(tmp_path / "sources")
    path = files["ledger.jsonl"]
    alias = path.parent / "alias"
    os.link(path, alias)
    with pytest.raises(ValidationError):
        transfer.snapshot(files, deadline=deadline())
    alias.unlink()
    bad = dict(files)
    bad["raw/" + "a" * 64 + "/bad"] = path
    with pytest.raises(ValidationError):
        transfer.snapshot(bad, deadline=deadline())
    with pytest.raises(ValidationError):
        transfer.snapshot(files, deadline=0)
    path.unlink()
    path.symlink_to(path.parent / "other")
    with pytest.raises(OSError):
        transfer.snapshot(files, deadline=deadline())


def test_no_overwrite_and_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = files_at(tmp_path / "sources")
    trusted = digest_of(transfer.snapshot(files, deadline=deadline()))
    dest = tmp_path / "kit"
    dest.mkdir(mode=0o700)
    (dest / "keep").write_bytes(b"existing")
    with pytest.raises(ValidationError):
        transfer.export(files, dest, trusted=trusted, deadline=deadline(), reserve=lambda _: None)
    assert (dest / "keep").read_bytes() == b"existing"
    (dest / "keep").unlink()
    dest.rmdir()

    def refuse(_: int) -> None:
        raise RuntimeError("capacity")

    with pytest.raises(RuntimeError):
        transfer.export(files, dest, trusted=trusted, deadline=deadline(), reserve=refuse)
    assert not list(tmp_path.glob(".bettong-transfer-*"))

    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("publish failed")

    monkeypatch.setattr(transfer, "_publish", fail)
    with pytest.raises(RuntimeError):
        transfer.export(files, dest, trusted=trusted, deadline=deadline(), reserve=lambda _: None)
    assert not dest.exists()
    assert not list(tmp_path.glob(".bettong-transfer-*"))


def test_atomic_no_replace_and_size_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir(mode=0o700)
    target.mkdir(mode=0o700)
    with pytest.raises(OSError):
        transfer._publish(source, target)
    assert source.is_dir() and target.is_dir()
    files = files_at(tmp_path / "sources")
    monkeypatch.setattr(transfer, "MAX_BYTES", 5)
    with pytest.raises(ValidationError):
        transfer.snapshot(files, deadline=deadline())


def test_source_change_during_export_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = files_at(tmp_path / "sources")
    trusted = digest_of(transfer.snapshot(files, deadline=deadline()))
    original = transfer._read
    changed = False

    def mutate(
        path: Path,
        name: str,
        until: float,
        output: object = None,
        check: object = None,
        expected_size: int | None = None,
    ):
        nonlocal changed
        if output is not None and name == "ledger.jsonl" and not changed:
            path.write_bytes(b"other")
            changed = True
        return original(path, name, until, output, check, expected_size)

    monkeypatch.setattr(transfer, "_read", mutate)
    with pytest.raises(ValidationError):
        transfer.export(files, tmp_path / "kit", trusted=trusted, deadline=deadline(), reserve=lambda _: None)
    assert not (tmp_path / "kit").exists()
    assert not list(tmp_path.glob(".bettong-transfer-*"))


def test_source_replaced_after_copy_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = files_at(tmp_path / "sources")
    trusted = digest_of(transfer.snapshot(files, deadline=deadline()))
    original = transfer.verify

    def swap(*args: object, **kwargs: object):
        result = original(*args, **kwargs)
        files["ledger.jsonl"].write_bytes(b"changed")
        return result

    monkeypatch.setattr(transfer, "verify", swap)
    with pytest.raises(ValidationError):
        transfer.export(files, tmp_path / "kit", trusted=trusted, deadline=deadline(), reserve=lambda _: None)
    assert not (tmp_path / "kit").exists()


def test_allocated_budget_exceeded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = files_at(tmp_path / "sources")
    trusted = digest_of(transfer.snapshot(files, deadline=deadline()))
    monkeypatch.setattr(transfer, "_blocks", lambda _: 200_000_000_000)
    with pytest.raises(ValidationError):
        transfer.export(files, tmp_path / "kit", trusted=trusted, deadline=deadline(), reserve=lambda _: None)
    assert not list(tmp_path.glob(".bettong-transfer-*"))


def test_swapped_stage_is_not_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = files_at(tmp_path / "sources")
    trusted = digest_of(transfer.snapshot(files, deadline=deadline()))

    def swap(source: Path, target: Path) -> None:
        source.rename(tmp_path / "original-stage")
        source.mkdir(mode=0o700)
        (source / "preserve").write_bytes(b"evidence")
        raise RuntimeError("stage replaced")

    monkeypatch.setattr(transfer, "_publish", swap)
    with pytest.raises(RuntimeError):
        transfer.export(files, tmp_path / "kit", trusted=trusted, deadline=deadline(), reserve=lambda _: None)
    assert list(tmp_path.glob(".bettong-transfer-*/preserve"))
    assert (tmp_path / "original-stage").is_dir()


def test_named_inode_must_remain_the_open_file(tmp_path: Path) -> None:
    files = files_at(tmp_path / "sources")
    path = files["ledger.jsonl"]

    def swap() -> None:
        path.rename(path.parent / "old")
        path.write_bytes(b"ledger")
        path.chmod(0o600)

    with pytest.raises(ValidationError):
        transfer._read(path, "ledger.jsonl", deadline(), io.BytesIO(), swap, 6)


def test_total_equal_to_limit_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = files_at(tmp_path / "sources")
    monkeypatch.setattr(transfer, "MAX_BYTES", 14)
    with pytest.raises(ValidationError):
        transfer.snapshot(files, deadline=deadline())


def test_zip_asset_roundtrip(tmp_path: Path) -> None:
    files = files_at(tmp_path / "sources")
    payload = b"opaque zip bytes, not extracted"
    sha = hashlib.sha256(payload).hexdigest()
    source = tmp_path / "sources" / "document"
    source.write_bytes(payload)
    source.chmod(0o600)
    files[f"assets/{sha}.zip"] = source
    inventory = transfer.snapshot(files, deadline=deadline())
    trusted = digest_of(inventory)
    dest = tmp_path / "kit"
    transfer.export(files, dest, trusted=trusted, deadline=deadline(), reserve=lambda _: None)
    assert transfer.verify(dest, trusted=trusted, deadline=deadline()) == inventory
    assert (dest / "assets" / f"{sha}.zip").read_bytes() == payload


def test_growth_after_reservation_refused_before_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = files_at(tmp_path / "sources")
    trusted = digest_of(transfer.snapshot(files, deadline=deadline()))
    original = transfer._read
    written = []

    def observe(
        path: Path,
        name: str,
        until: float,
        output: object = None,
        check: object = None,
        expected_size: int | None = None,
    ):
        try:
            return original(path, name, until, output, check, expected_size)
        finally:
            if output is not None and name == "ledger.jsonl":
                written.append(os.fstat(output.fileno()).st_size)

    def reserve(_: int) -> None:
        files["ledger.jsonl"].write_bytes(b"x" * (2 * 1024 * 1024))

    monkeypatch.setattr(transfer, "_read", observe)
    with pytest.raises(ValidationError):
        transfer.export(files, tmp_path / "kit", trusted=trusted, deadline=deadline(), reserve=reserve)
    assert written == [0]
    assert not (tmp_path / "kit").exists()
    assert not list(tmp_path.glob(".bettong-transfer-*"))


def test_growth_during_copy_never_writes_past_authenticated_length(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = files_at(tmp_path / "sources")
    path = files["ledger.jsonl"]
    out = io.BytesIO()
    monkeypatch.setattr(transfer, "_BLOCK", 4)

    def grow() -> None:
        with path.open("ab") as source:
            source.write(b"x" * 100)

    with pytest.raises(ValidationError):
        transfer._read(path, "ledger.jsonl", deadline(), out, grow, 6)
    assert len(out.getvalue()) <= 6
