"""Fresh reader agreement must never repair or replace a committed pack."""

from collections.abc import Iterator
from pathlib import Path

import pytest

from bettong.errors import BettongError
from bettong.store import Store
from bettong.stream_lifecycle import _compare_pack


@pytest.fixture
def agreement(tmp_path: Path) -> Iterator[tuple[Store, str, Path]]:
    with Store(tmp_path / "store") as store:
        pin = store.put_pack(iter([b'{"a":1}', b'{"a":2}']))
        yield store, pin, store.root / "assets" / (pin + ".jsonl")


def test_pinned_agreement_exact_match_is_read_only(agreement: tuple[Store, str, Path]) -> None:
    store, pin, path = agreement
    before = path.stat()
    _compare_pack(store, pin, iter([b'{"a":1}', b'{"a":2}']))
    assert path.read_bytes() == b'{"a":1}\n{"a":2}\n'
    assert path.stat().st_ino == before.st_ino
    assert path.stat().st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize("mode", ["missing", "corrupt"])
def test_missing_or_corrupt_pack_is_not_repaired(agreement: tuple[Store, str, Path], mode: str) -> None:
    store, pin, path = agreement
    if mode == "missing":
        path.unlink()
    else:
        path.write_bytes(b"corrupt\n")
    with pytest.raises(BettongError) as error:
        _compare_pack(store, pin, iter([b'{"a":1}', b'{"a":2}']))
    assert error.value.code == ("object_missing" if mode == "missing" else "stream_mismatch")
    assert not path.exists() if mode == "missing" else path.read_bytes() == b"corrupt\n"


@pytest.mark.parametrize("lines", [[b'{"a":1}', b'{"a":3}'], [b'{"a":1}'], [b'{"a":1}', b'{"a":2}', b"{}"]])
def test_fresh_disagreement_or_length_mismatch_is_rejected(
    agreement: tuple[Store, str, Path], lines: list[bytes]
) -> None:
    store, pin, path = agreement
    with pytest.raises(BettongError) as error:
        _compare_pack(store, pin, iter(lines))
    assert error.value.code == "stream_mismatch"
    assert path.read_bytes() == b'{"a":1}\n{"a":2}\n'


def test_pack_changed_during_comparison_is_rejected(agreement: tuple[Store, str, Path]) -> None:
    store, pin, path = agreement

    def lines() -> Iterator[bytes]:
        yield b'{"a":1}'
        yield b'{"a":2}'
        path.write_bytes(b"changed\n")

    with pytest.raises(BettongError) as error:
        _compare_pack(store, pin, lines())
    assert error.value.code == "stream_mismatch"
    assert path.read_bytes() == b"changed\n"


def test_pack_deleted_during_comparison_is_rejected(agreement: tuple[Store, str, Path]) -> None:
    store, pin, path = agreement

    def lines() -> Iterator[bytes]:
        yield b'{"a":1}'
        yield b'{"a":2}'
        path.unlink()

    with pytest.raises(BettongError) as error:
        _compare_pack(store, pin, lines())
    assert error.value.code == "stream_mismatch"
    assert not path.exists()
