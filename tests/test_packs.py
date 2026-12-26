"""Packs, the external sort and sort keys: round trips, damage, caps, scratch files and memory."""

import os
import random
import signal
from collections.abc import Iterable, Iterator
from itertools import product
from pathlib import Path

import pytest
from test_store import _files, _python, _sha, _tree

from bettong import store as store_module
from bettong.canonical import canonical_json_bytes
from bettong.errors import BettongError, PolicyDeniedError, PreconditionError, ValidationError
from bettong.store import Store, sort_key

Item = tuple[bytes, bytes]

VALUES = [
    {"b": [1, -2, 10**30], "a": "é"},
    ["\u2028\u2029\x85\x0b\x0c\x1c\r\n\0", "\U0001f600"],  # separators that splitlines() would cut at
    "",
    0,
    1.5,
    None,
    True,
    {},
    [],
]
LINES = [canonical_json_bytes(value) for value in VALUES]
PACK = b"".join(line + b"\n" for line in LINES)
GOOD = b'{"n":1}\n{"n":2}\n{"n":3}\n'


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "store"


@pytest.fixture
def store(root: Path) -> Iterator[Store]:
    with Store(root) as opened:
        yield opened


def _code(call: object, *arguments: object) -> str:
    with pytest.raises(BettongError) as caught:
        call(*arguments)  # type: ignore[operator]
    return caught.value.code


def _plant(store: Store, data: bytes, digest: str | None = None) -> str:
    """Write data as a pack file, by default under its own digest, so that only the format can be refused."""
    digest = digest or _sha(data)
    (store.root / "assets" / f"{digest}.jsonl").write_bytes(data)
    return digest


def _bounds(monkeypatch: pytest.MonkeyPatch, held: int, held_bytes: int) -> None:
    monkeypatch.setattr(store_module, "MAX_HELD", held)
    monkeypatch.setattr(store_module, "MAX_HELD_BYTES", held_bytes)


def _disk(root: Path) -> int:
    """Bytes of every file below root except the lock."""
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file() and p.name != ".lock")


def _random_items(seed: int, count: int) -> list[Item]:
    """Random (key, line) pairs over all kinds of bytes, with many shared prefixes and exact duplicates."""
    chance = random.Random(seed)
    alphabet = [b"\0", b"\n", b"a", b"b", b"\xff", b"\r", b"\x80"]

    def text() -> bytes:
        return b"".join(chance.choices(alphabet, k=chance.choice([0, 1, 1, 2, 3, 9])))

    items = [(text(), text()) for _ in range(count)]
    if count > 2:
        items[::3] = chance.choices(items, k=len(items[::3]))
    return items


# --- packs: round trip ---


def test_pack_round_trips_under_the_digest_of_its_bytes(store: Store) -> None:
    digest = store.put_pack(LINES)
    path = store.root / "assets" / f"{digest}.jsonl"
    assert digest == _sha(PACK)
    assert path.read_bytes() == PACK
    assert store.get_pack(digest) == VALUES
    inode = path.stat().st_ino
    assert store.put_pack(iter(LINES)) == digest
    assert path.stat().st_ino == inode
    assert _files(store.root) == {f"assets/{digest}.jsonl": PACK}
    assert store.put_pack(LINES[::-1]) != digest  # order is part of the content


@pytest.mark.parametrize("count", [1, 255, 256, 257, 1000])
def test_every_line_of_a_long_pack_is_kept(store: Store, count: int) -> None:
    digest = store.put_pack(b"%d" % number for number in range(count))
    assert digest == _sha(b"".join(b"%d\n" % number for number in range(count)))
    assert store.get_pack(digest) == list(range(count))


@pytest.mark.parametrize("bad", [b"", b"1\n2"], ids=["empty", "break"])
def test_put_pack_checks_every_line_of_a_long_pack(store: Store, bad: bytes) -> None:
    assert _code(store.put_pack, [b"1"] * 700 + [bad] + [b"1"] * 5) == "pack_invalid"
    assert _files(store.root) == {}


def test_put_repairs_a_damaged_pack_and_a_reader_serves_it(store: Store) -> None:
    digest = store.put_pack(LINES)
    _plant(store, b"tampered", digest)
    assert store.put_pack(LINES) == digest
    with Store(store.root, readonly=True) as reader:
        assert reader.get_pack(digest) == VALUES
    store.close()
    assert store.get_pack(digest) == VALUES


@pytest.mark.parametrize(
    "lines",
    [[], [b""], [b"1", b""], [b"", b"1"], [b"1\n"], [b"1\n2"], [b"1", b"\n"], [b"[1,\n2]"]],
    ids=repr,
)
def test_put_pack_refuses_what_is_not_one_line_each(store: Store, lines: list[bytes]) -> None:
    assert _code(store.put_pack, iter(lines)) == "pack_invalid"
    assert _files(store.root) == {}


# --- packs: damage ---


@pytest.mark.parametrize(
    "damaged",
    [
        GOOD.replace(b"2", b"5"),  # still canonical lines: only the hash can tell
        GOOD[:-1],
        GOOD[:-4],
        GOOD[: GOOD.index(b"\n") + 1],  # cut at a line boundary
        GOOD + b'{"n":4}\n',
        GOOD + b"\n",
        b"",
        b"not json\n",  # hashed before it is parsed
    ],
    ids=["changed", "no-newline", "cut", "lines-lost", "grown", "empty-line", "emptied", "not-json"],
)
def test_pack_that_differs_from_its_digest_is_corrupt(store: Store, damaged: bytes) -> None:
    digest = _plant(store, damaged, _sha(GOOD))
    assert _code(store.get_pack, digest) == "object_corrupt"


@pytest.mark.parametrize(
    "data",
    [b'{"n":1}', b"1\n2", b"\n", b"\n1\n", b"1\n\n2\n", b"1\n\n", b""],
    ids=[
        "no-newline",
        "last-no-newline",
        "only-newline",
        "empty-first",
        "empty-middle",
        "empty-last",
        "empty",
    ],
)
def test_pack_with_a_bad_line_structure_is_corrupt(store: Store, data: bytes) -> None:
    """Each file is named after its own bytes, so the hash agrees and the format check must refuse."""
    assert _code(store.get_pack, _plant(store, data)) == "object_corrupt"


@pytest.mark.parametrize(
    "line",
    [
        b'{"a":1,"a":2}',
        b'{"b":1,"a":2}',
        b'{"a": 1}',
        b" 1",
        b"1\r",
        b"1.50",
        b'"\\u00e9"',
        b"NaN",
        b"{",
        b"1 2",
        b'"\xff"',
        b'"\\ud800"',
        b"\xef\xbb\xbf1",
    ],
    ids=repr,
)
def test_pack_with_a_line_that_is_not_canonical_json_is_refused(store: Store, line: bytes) -> None:
    digest = _plant(store, b"1\n" + line + b"\n2\n")
    with pytest.raises(ValidationError) as caught:
        store.get_pack(digest)
    assert caught.value.code in {"object_corrupt", "invalid_json", "not_canonical", "pack_invalid"}


@pytest.mark.parametrize("plant", ["link", "dangling", "folder", "fifo"])
def test_pack_replaced_by_something_else_is_refused(store: Store, tmp_path: Path, plant: str) -> None:
    digest = store.put_pack(LINES)
    path = store.root / "assets" / f"{digest}.jsonl"
    path.unlink()
    target = tmp_path / "target"
    if plant != "dangling":
        target.write_bytes(PACK)
    if plant == "folder":
        path.mkdir()
    elif plant == "fifo":
        os.mkfifo(path)
    else:
        path.symlink_to(target)
    assert _code(store.get_pack, digest) == "store_path_unsafe"
    assert _code(store.put_pack, LINES) == "store_path_unsafe"
    assert not target.exists() or target.read_bytes() == PACK


def test_absent_pack_and_bad_digest_are_refused(store: Store) -> None:
    assert _code(store.get_pack, _sha(GOOD)) == "object_missing"
    for value in ("../latest", _sha(GOOD).upper(), "", None):
        assert _code(store.get_pack, value) == "invalid_digest"


def test_pack_over_the_limit_is_refused_before_it_is_read(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert store_module.MAX_PACK_BYTES == 1 << 30
    digest = store.put_pack(LINES)
    monkeypatch.setattr(store_module, "MAX_PACK_BYTES", len(PACK))
    assert store.get_pack(digest) == VALUES
    monkeypatch.setattr(store_module, "MAX_PACK_BYTES", len(PACK) - 1)
    (store.root / "assets" / f"{digest}.jsonl").chmod(0)  # any attempt to read it would now show
    assert _code(store.get_pack, digest) in {"object_corrupt", "object_too_large"}
    monkeypatch.setattr(store_module, "MAX_PACK_BYTES", len(PACK))
    assert _code(store.get_pack, digest) == "file_unreadable"  # so the check above did not read it


# --- packs: failures and caps ---


def test_a_pack_that_would_pass_the_cap_does_not_advise_raising_it(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(store_module, "MAX_PACK_BYTES", len(PACK) - 1)
    with pytest.raises(BettongError) as caught:
        store.put_pack(LINES)
    assert caught.value.code == "object_too_large"
    assert "fixed" in caught.value.next_action and "raise" not in caught.value.next_action


def test_put_pack_that_fails_half_way_leaves_nothing(store: Store) -> None:
    def lines() -> Iterator[bytes]:
        yield from [b"1"] * 1000
        raise LookupError("source failed")

    with pytest.raises(LookupError):
        store.put_pack(lines())
    assert _files(store.root) == {}


def test_put_pack_stops_at_the_byte_cap_and_leaves_nothing(root: Path) -> None:
    pulled: list[int] = []

    def lines() -> Iterator[bytes]:
        for number in range(10**6):
            pulled.append(number)
            assert _disk(root) <= len(PACK)
            yield b"12345"

    with Store(root, max_total_bytes=len(PACK)) as store:
        assert _code(store.put_pack, lines()) == "store_cap_exceeded"
        assert len(pulled) < 10**4  # the cap is checked as lines arrive, not after all of them
        assert _files(root) == {}
        store.put_pack(LINES)  # exactly the cap, so the failure counted nothing
        assert _code(store.put_pack, [b"1"]) == "store_cap_exceeded"
    with Store(root, max_total_bytes=len(PACK) + 1) as reopened:
        assert _code(reopened.put_pack, [b"1"]) == "store_cap_exceeded"  # packs are counted on open


def test_read_only_and_closed_stores_refuse_to_write_packs_or_sort(store: Store) -> None:
    digest = store.put_pack(LINES)
    before = _tree(store.root)
    with Store(store.root, readonly=True) as reader:
        for items in ([], [(b"k", b"v")]):
            assert _code(lambda items=items: list(reader.sorted_lines(items))) == "store_readonly"
        assert _code(reader.put_pack, [b"1"]) == "store_readonly"
        assert reader.get_pack(digest) == VALUES
    store.close()
    for items in ([], [(b"k", b"v")]):
        assert _code(lambda items=items: list(store.sorted_lines(items))) == "store_closed"
    assert _code(store.put_pack, [b"1"]) == "store_closed"
    assert _tree(store.root) == before


# --- external sort: results ---


@pytest.mark.parametrize("held_bytes", [1, 7, 40, 1 << 20])
@pytest.mark.parametrize("held", [1, 2, 7, 10**6])
def test_sorted_lines_equals_sorted_under_any_bounds(
    store: Store, monkeypatch: pytest.MonkeyPatch, held: int, held_bytes: int
) -> None:
    """The counts give no run, one, several and more than 64."""
    _bounds(monkeypatch, held, held_bytes)
    for count in (0, 1, 2, 7, 64, 65, 66, 300):
        items = _random_items(count, count)
        assert list(store.sorted_lines(iter(items))) == sorted(items), count
    assert _files(store.root) == {}


def test_sorted_lines_merges_in_more_than_two_rounds(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _bounds(monkeypatch, 1, 1 << 20)
    items = _random_items(1, 64 * 64 + 5)
    assert list(store.sorted_lines(iter(items))) == sorted(items)
    assert _files(store.root) == {}


@pytest.mark.parametrize("held", [1, 100])
def test_sorted_lines_orders_by_key_then_line_and_keeps_equal_items(
    store: Store, monkeypatch: pytest.MonkeyPatch, held: int
) -> None:
    _bounds(monkeypatch, held, 1 << 20)
    ordered = [
        (b"", b""),
        (b"", b"z"),
        (b"a", b"b"),
        (b"a", b"b"),
        (b"a", b"zz"),
        (b"a\0", b""),
        (b"ab", b"a"),
    ]
    assert list(store.sorted_lines(reversed(ordered))) == ordered


@pytest.mark.parametrize("held_bytes", [1, 1000])
def test_sorted_lines_takes_items_larger_than_the_bounds(
    store: Store, monkeypatch: pytest.MonkeyPatch, held_bytes: int
) -> None:
    _bounds(monkeypatch, 3, held_bytes)
    large = bytes(range(256)) * 12_000  # 3 MB, longer than any read chunk
    items = [(b"b", large), (large, b""), (b"a", b"1"), (b"b", large[::-1])]
    assert list(store.sorted_lines(iter(items))) == sorted(items)


def test_two_sorts_at_once_and_one_feeding_another(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    _bounds(monkeypatch, 2, 1 << 20)
    first, second = _random_items(2, 200), _random_items(3, 150)
    one, two = store.sorted_lines(iter(first)), store.sorted_lines(iter(second))
    got_one, got_two = [next(one)], [next(two)]
    for _ in range(100):
        got_one.append(next(one))
        got_two.append(next(two))
    got_one += list(one)  # ending one sort leaves the other's runs alone
    got_two += list(two)
    assert (got_one, got_two) == (sorted(first), sorted(second))
    assert list(store.sorted_lines(store.sorted_lines(iter(first)))) == sorted(first)
    abandoned = store.sorted_lines(iter(first))
    next(abandoned)
    kept = store.sorted_lines(iter(second))
    head = next(kept)
    abandoned.close()  # type: ignore[attr-defined]
    assert [head, *kept] == sorted(second)
    assert _files(store.root) == {}


CHANGES = {
    "last byte": lambda data: data[:-1] + b"y",
    "cut short": lambda data: data[:-1],
    "half a header": lambda data: data + b"\1",
    "huge length": lambda data: b"\xff" * 8 + data[8:],
}


@pytest.mark.parametrize("merge", [64, 2])  # read by the last merge, or by a round before it
@pytest.mark.parametrize("change", CHANGES)
def test_a_changed_run_is_refused_by_the_time_it_ends(
    store: Store, monkeypatch: pytest.MonkeyPatch, change: str, merge: int
) -> None:
    monkeypatch.setattr(store_module, "MAX_HELD", 4)
    monkeypatch.setattr(store_module, "MAX_MERGE", merge)
    original = store._read_run
    # Retain the generators as a traceback or debugger may do. Closing must not depend on collection.
    readers = []

    def track(run: tuple[Path, str, int]) -> Iterator[Item]:
        reader = original(run)
        readers.append(reader)
        return reader

    monkeypatch.setattr(store, "_read_run", track)

    def items() -> Iterator[Item]:
        yield from ((b"%02d" % number, b"x") for number in range(12))
        for run in (store.root / "scratch").iterdir():  # three runs, all written, none read yet
            run.write_bytes(CHANGES[change](run.read_bytes()))

    assert _code(list, store.sorted_lines(items())) == "object_corrupt"
    assert readers and all(reader.gi_frame is None for reader in readers)
    assert _files(store.root) == {}


# --- external sort: scratch and caps ---


def test_scratch_is_gone_after_finishing_closing_early_and_failing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bounds(monkeypatch, 2, 1 << 20)
    digest = store.put_pack(LINES)
    held = _files(store.root)
    items = _random_items(4, 300)

    assert len(list(store.sorted_lines(iter(items)))) == 300
    assert _files(store.root) == held
    entries = set(_tree(store.root))

    early = store.sorted_lines(iter(items))
    next(early)
    assert set(_files(store.root)) > set(held)  # the sort did spill, so the checks here mean something
    early.close()  # type: ignore[attr-defined]
    assert _files(store.root) == held

    def failing() -> Iterator[Item]:
        yield from items[:100]
        raise LookupError("source failed")

    with pytest.raises(LookupError):
        list(store.sorted_lines(failing()))
    assert _files(store.root) == held

    with pytest.raises(LookupError):
        for _item in store.sorted_lines(iter(items)):
            raise LookupError("consumer failed")
    assert _files(store.root) == held
    assert set(_tree(store.root)) == entries  # no folder piles up from one sort to the next
    assert store.get_pack(digest) == VALUES


@pytest.mark.parametrize(("held", "held_bytes"), [(5, 1 << 30), (10**9, 500)], ids=["items", "bytes"])
def test_each_bound_alone_limits_what_stays_in_memory(
    store: Store, monkeypatch: pytest.MonkeyPatch, held: int, held_bytes: int
) -> None:
    _bounds(monkeypatch, held, held_bytes)
    size = 100
    in_memory = held if held < 10**9 else held_bytes // size

    def items() -> Iterator[Item]:
        for number in range(200):
            assert _disk(store.root) >= (number - in_memory - 1) * size
            yield b"%010d" % (199 - number), b"x" * (size - 10)

    assert len(list(store.sorted_lines(items()))) == 200


def test_byte_cap_counts_scratch_and_releases_it(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _bounds(monkeypatch, 10, 1 << 20)
    items = [(b"%06d" % number, b"x" * 94) for number in range(200)]  # 20,000 bytes
    most: list[int] = []

    def watched() -> Iterator[Item]:
        for item in items:
            most.append(_disk(root))
            yield item

    with Store(root, max_total_bytes=5_000) as store:
        assert _code(lambda: list(store.sorted_lines(watched()))) == "store_cap_exceeded"
        assert max(most) <= 5_000
        assert _files(root) == {}
        store.ingest_stream([b"y" * 5_000])  # nothing of the failed sort is still counted
    with Store(root, max_total_bytes=105_000) as store:
        for _ in range(8):  # finished sorts leave nothing counted either
            assert len(list(store.sorted_lines(iter(items)))) == 200
        stopped = store.sorted_lines(iter(items))
        next(stopped)
        assert _code(store.ingest_stream, [b"z" * 90_000]) == "store_cap_exceeded"  # runs hold room
        stopped.close()  # type: ignore[attr-defined]
        store.ingest_stream([b"z" * 100_000])


def test_runs_are_merged_without_running_out_of_file_handles(root: Path) -> None:
    code = """
import resource
from bettong import store
store.MAX_HELD = 1
resource.setrlimit(resource.RLIMIT_NOFILE, (96, resource.getrlimit(resource.RLIMIT_NOFILE)[1]))
with store.Store(Path(sys.argv[1])) as opened:
    out = list(opened.sorted_lines((b"%06d" % (999 - n), b"") for n in range(1000)))
print(len(out), out == sorted(out))
"""
    result = _python(code, root)
    assert result.stdout == "1000 True\n", result.stderr


@pytest.mark.parametrize("moment", ["reading", "merging"])
def test_next_writer_sweeps_the_scratch_of_a_killed_process(root: Path, moment: str) -> None:
    code = """
import signal
from bettong import store
store.MAX_HELD = 1
def items():
    for n in range(200):
        if n == 150 and sys.argv[2] == "reading":
            os.kill(os.getpid(), signal.SIGKILL)
        yield b"%06d" % n, b"x" * 100
out = store.Store(Path(sys.argv[1])).sorted_lines(items())
next(out)
os.kill(os.getpid(), signal.SIGKILL)
"""
    result = _python(code, root, moment)
    assert result.returncode == -signal.SIGKILL, result.stderr
    left = _files(root)
    assert left, "nothing was on disk when the process died, so there is nothing to sweep"
    Store(root, readonly=True).close()
    assert _files(root) == left
    with Store(root, max_total_bytes=10) as store:
        assert _files(root) == {}
        store.ingest_stream([b"x" * 10])


def test_scratch_folder_replaced_by_a_link_is_refused(
    store: Store, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bounds(monkeypatch, 1, 1 << 20)
    running = store.sorted_lines(iter(_random_items(5, 20)))
    next(running)
    (folder,) = {Path(name).parts[0] for name in _files(store.root)}
    running.close()  # type: ignore[attr-defined]
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_bytes(b"keep")
    scratch = store.root / folder
    if scratch.exists():
        scratch.rmdir()
    scratch.symlink_to(outside)
    assert _code(lambda: list(store.sorted_lines(iter(_random_items(5, 20))))) == "store_path_unsafe"
    store.close()
    with pytest.raises((ValidationError, PreconditionError, PolicyDeniedError)) as caught:
        Store(store.root)
    assert caught.value.code == "store_path_unsafe"
    assert _files(outside) == {"keep": b"keep"}


def test_memory_stays_bounded_for_a_large_input(root: Path) -> None:
    code = """
import tracemalloc
from bettong import store
store.MAX_HELD, store.MAX_HELD_BYTES = 1000, 1 << 17
count, last = 0, b""
with store.Store(Path(sys.argv[1])) as opened:
    tracemalloc.start()
    items = ((b"%08d" % (n * 7919 % 100_000), bytes(200)) for n in range(100_000))
    for key, line in opened.sorted_lines(items):
        assert key > last
        last, count = key, count + 1
    print(count, tracemalloc.get_traced_memory()[1])
"""
    result = _python(code, root)
    assert result.returncode == 0, result.stderr
    count, peak = map(int, result.stdout.split())
    assert count == 100_000
    assert peak < 8_000_000  # the input alone is over 20 MB


# --- sort keys ---


def _assert_keys_order_like_tuples(tuples: Iterable[tuple[str, ...]]) -> None:
    ordered = sorted(set(tuples))
    keys = [sort_key(*parts) for parts in ordered]
    assert all(isinstance(key, bytes) for key in keys)
    wrong = [(a, b) for a, b, x, y in zip(ordered, ordered[1:], keys, keys[1:], strict=False) if not x < y]
    assert wrong[:3] == []


def test_sort_key_orders_every_small_tuple_like_the_tuple() -> None:
    """Every tuple of up to three texts of up to two of the characters a separator or escape would use."""
    for alphabet in (["\0", "\x01", "\x02"], ["\0", "a", "\U0010ffff"]):
        texts = ["".join(chars) for size in range(3) for chars in product(alphabet, repeat=size)]
        _assert_keys_order_like_tuples(t for size in range(4) for t in product(texts, repeat=size))


def test_sort_key_orders_random_texts_like_the_tuple() -> None:
    chance = random.Random(7)
    alphabet = ["\0", "\x01", "\x02", "/", "a", "b", "\x7f", "\x80", "é", "\u0100", "\u2028"]
    alphabet += ["\ud7ff", "\ue000", "\uffff", "\U00010000", "\U0001f600", "\U0010ffff"]
    stems = ["", "a", "unit-1", "é\0", "\U00010000"]

    def text() -> str:
        return chance.choice(stems) + "".join(chance.choices(alphabet, k=chance.randrange(4)))

    _assert_keys_order_like_tuples(tuple(text() for _ in range(chance.randrange(5))) for _ in range(20_000))
