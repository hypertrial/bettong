"""Private store: addressing, dedupe, corruption, caps, pointers, path safety and the writer lock."""

import errno
import hashlib
import os
import random
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from bettong import store as store_module
from bettong.canonical import canonical_json_bytes, loads_strict
from bettong.errors import BettongError, BlockedError, PolicyDeniedError, PreconditionError, ValidationError
from bettong.store import Store


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


RAW, ZIP, PARSED = b"raw bytes", b"PK zip bytes", b"parsed"
ASSET = {"b": 1, "a": "é"}
ASSET_BYTES = b'{"a":"\xc3\xa9","b":1}'  # canonical form, by hand
KEY = "ab" * 32
ABSENT = "0" * 64
RAW_FILE = f"raw/{_sha(RAW)}"
ASSET_FILE = f"assets/{_sha(ASSET_BYTES)}.json"
ZIP_FILE = f"assets/{_sha(ZIP)}.zip"
CACHE_FILE = f"cache/{KEY}/{_sha(PARSED)}"
LEFTOVER = f".{'f' * 32}.tmp"

Operation = Callable[[Store], object]
READS: dict[str, Operation] = {
    RAW_FILE: lambda s: s.raw_path(_sha(RAW)).read_bytes(),
    ASSET_FILE: lambda s: s.get_asset(_sha(ASSET_BYTES)),
    ZIP_FILE: lambda s: s.get_asset_bytes(_sha(ZIP)),
    CACHE_FILE: lambda s: s.cache_get(KEY, _sha(PARSED)),
    "latest.json": lambda s: s.get_pointer("latest"),
}
WRITES: dict[str, Operation] = {
    RAW_FILE: lambda s: s.ingest_stream([RAW]),
    ASSET_FILE: lambda s: s.put_asset(ASSET),
    ZIP_FILE: lambda s: s.put_asset_bytes(ZIP),
    CACHE_FILE: lambda s: s.cache_put(KEY, PARSED),
    "latest.json": lambda s: s.set_pointer("latest", _sha(ASSET_BYTES), _accept),
}
CONTENTS = {
    RAW_FILE: RAW,
    ASSET_FILE: ASSET_BYTES,
    ZIP_FILE: ZIP,
    CACHE_FILE: PARSED,
    "latest.json": b'{"digest":"%s"}' % _sha(ASSET_BYTES).encode(),
}
OBJECTS = [RAW_FILE, ASSET_FILE, ZIP_FILE]


def _accept(_payload: Any) -> None:
    return None


def _name(value: object) -> str | None:
    return value.split("/")[0] + Path(value).suffix if isinstance(value, str) else None


def _tree(root: Path) -> dict[str, bytes | str | None]:
    """Return every entry below root: file bytes, symlink target, or None for a folder or other node."""
    return {
        str(path.relative_to(root)): os.readlink(path)
        if path.is_symlink()
        else (path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }


def _files(root: Path) -> dict[str, bytes | str]:
    return {
        name: data for name, data in _tree(root).items() if data is not None and Path(name).name != ".lock"
    }


def _python(code: str, *arguments: object) -> subprocess.CompletedProcess[str]:
    prelude = "import os, sys\nfrom pathlib import Path\n"
    command = [sys.executable, "-c", prelude + code, *map(str, arguments)]
    return subprocess.run(command, capture_output=True, text=True, timeout=60)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "store"


@pytest.fixture
def store(root: Path) -> Iterator[Store]:
    """An open writer holding one of everything, with latest set and candidate unset."""
    with Store(root) as opened:
        for write in WRITES.values():
            write(opened)
        yield opened


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    folder = tmp_path / "outside"
    folder.mkdir()
    return folder


# --- addressing, dedupe, corruption ---


def test_layout_is_digest_addressed_and_writes_are_deduplicated(store: Store, tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(RAW)
    before = {name: (store.root / name).stat().st_ino for name in CONTENTS}
    assert store.ingest_file(source) == _sha(RAW)
    assert store.ingest_stream([RAW[:3], b"", RAW[3:]]) == (_sha(RAW), len(RAW))
    assert store.put_asset({"a": "é", "b": 1}) == _sha(ASSET_BYTES)
    assert store.put_asset_bytes(ZIP) == _sha(ZIP)
    assert store.cache_put(KEY, PARSED) == _sha(PARSED)
    assert _files(store.root) == CONTENTS
    after = {name: (store.root / name).stat().st_ino for name in OBJECTS + [CACHE_FILE]}
    assert after == {name: before[name] for name in after}


def test_reads_return_what_was_stored(store: Store) -> None:
    assert [read(store) for read in READS.values()] == [RAW, ASSET, ZIP, PARSED, _sha(ASSET_BYTES)]
    assert store.raw_path(_sha(RAW)) == store.root / RAW_FILE
    assert store.get_pointer("candidate") is None


def test_empty_stream_is_an_object(store: Store) -> None:
    assert store.ingest_stream([]) == (_sha(b""), 0)
    assert store.raw_path(_sha(b"")).read_bytes() == b""


@pytest.mark.parametrize("name", OBJECTS, ids=_name)
@pytest.mark.parametrize("damage", [b"", b"tampered", None], ids=["truncated", "changed", "deleted"])
def test_damaged_object_is_refused_then_repaired(store: Store, name: str, damage: bytes | None) -> None:
    path = store.root / name
    if damage is None:
        path.unlink()
    else:
        path.write_bytes(damage)
    with pytest.raises(PreconditionError if damage is None else ValidationError) as caught:
        READS[name](store)
    assert caught.value.code == ("object_missing" if damage is None else "object_corrupt")
    WRITES[name](store)
    READS[name](store)
    assert _files(store.root) == CONTENTS


def test_ingest_file_repairs_a_corrupt_object(store: Store, tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(RAW)
    (store.root / RAW_FILE).write_bytes(b"tampered")
    assert store.ingest_file(source) == _sha(RAW)
    assert store.raw_path(_sha(RAW)).read_bytes() == RAW


def test_corrupt_or_missing_cache_entry_is_absent(store: Store) -> None:
    (store.root / CACHE_FILE).write_bytes(b"tampered")
    assert store.cache_get(KEY, _sha(PARSED)) is None
    store.cache_put(KEY, PARSED)
    assert store.cache_get(KEY, _sha(PARSED)) == PARSED
    assert store.cache_get(KEY, ABSENT) is None
    assert store.cache_get("cd" * 32, _sha(PARSED)) is None  # another parser's key


def test_file_changing_during_ingest_is_stored_under_its_final_digest(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"before")
    real, changed = hashlib.file_digest, []

    def digest_then_change(*args: Any) -> Any:
        result = real(*args)
        if not changed:
            changed.append(source.write_bytes(b"after, and longer"))
        return result

    with Store(root) as store:
        monkeypatch.setattr(hashlib, "file_digest", digest_then_change)
        digest = store.ingest_file(source)
    assert changed
    assert digest == _sha(b"after, and longer")
    assert _files(root) == {f"raw/{digest}": b"after, and longer"}


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda path, target: path.symlink_to(target), "file_unreadable"),
        (lambda path, target: path.mkdir(), "file_unreadable"),
        (lambda path, target: os.mkfifo(path), "file_unreadable"),
        (lambda path, target: None, "file_missing"),
    ],
    ids=["symlink", "directory", "fifo", "missing"],
)
def test_ingest_file_takes_only_regular_files(
    store: Store, tmp_path: Path, make: Callable[[Path, Path], object], code: str
) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"new bytes")
    make(tmp_path / "given", target)
    with pytest.raises(PreconditionError) as caught:
        store.ingest_file(tmp_path / "given")
    assert caught.value.code == code
    assert _files(store.root) == CONTENTS


def test_ingest_file_refuses_a_device(store: Store) -> None:
    with pytest.raises(PreconditionError) as caught:
        store.ingest_file(Path(os.devnull))  # readable and seekable, so only the file type gives it away
    assert caught.value.code == "file_unreadable"
    assert _files(store.root) == CONTENTS


def test_error_from_the_chunk_source_passes_through_and_leaves_nothing(store: Store) -> None:
    def chunks() -> Iterator[bytes]:
        yield b"partial"
        raise ConnectionResetError("source failed")

    with pytest.raises(ConnectionResetError):
        store.ingest_stream(chunks())
    assert _files(store.root) == CONTENTS


# --- caps ---


@pytest.mark.parametrize(
    "write",
    [
        lambda s, source: s.ingest_stream([b"x" * 7]),
        lambda s, source: s.ingest_stream([b"xxx", b"yyy", b"z"]),
        lambda s, source: s.ingest_file(source),
        lambda s, source: s.put_asset("xxxxx"),
        lambda s, source: s.put_asset_bytes(b"x" * 7),
        lambda s, source: s.cache_put(KEY, b"x" * 7),
    ],
    ids=["before-stream", "during-stream", "file", "asset", "zip", "cache"],
)
def test_total_cap_refuses_and_leaves_the_total_unchanged(
    root: Path, tmp_path: Path, write: Callable[[Store, Path], object]
) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"x" * 7)
    held = {f"raw/{_sha(b'held')}": b"held"}
    with Store(root, max_total_bytes=10) as store:
        store.ingest_stream([b"held"])
        with pytest.raises(PolicyDeniedError) as caught:
            write(store, source)
        assert caught.value.code == "store_cap_exceeded"
        assert _files(root) == held
        store.ingest_stream([b"sixsix"])  # exactly the room that was left
        with pytest.raises(PolicyDeniedError):
            store.ingest_stream([b"1"])


def test_stream_never_puts_more_than_the_cap_on_disk(root: Path) -> None:
    sizes = []

    def chunks() -> Iterator[bytes]:
        for _ in range(5):
            sizes.append(sum(len(data) for data in _files(root).values()))
            yield b"1234"

    with Store(root, max_total_bytes=10) as store, pytest.raises(PolicyDeniedError):
        store.ingest_stream(chunks())
    assert sizes == [0, 4, 8]


def test_cap_counts_what_a_reopened_store_holds_and_nothing_else(store: Store) -> None:
    store.close()
    (store.root / "unrelated").write_bytes(b"x" * 1000)
    held = sum(map(len, CONTENTS.values()))
    with Store(store.root, max_total_bytes=held + 1) as reopened:
        with pytest.raises(PolicyDeniedError):
            reopened.ingest_stream([b"12"])
        reopened.ingest_stream([b"1"])


def test_full_store_still_accepts_an_intact_object_and_a_pointer_move(store: Store, tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(RAW)
    store.close()
    with Store(store.root, max_total_bytes=sum(map(len, CONTENTS.values()))) as full:
        assert full.ingest_file(source) == _sha(RAW)
        assert full.put_asset(ASSET) == _sha(ASSET_BYTES)
        full.set_pointer("latest", _sha(ASSET_BYTES), _accept)
        with pytest.raises(PolicyDeniedError) as caught:
            full.set_pointer("candidate", _sha(ASSET_BYTES), _accept)  # a new pointer needs room
        assert caught.value.code == "store_cap_exceeded"
    assert _files(store.root) == CONTENTS


def test_object_cap_allows_the_limit_and_refuses_one_byte_more(store: Store) -> None:
    with pytest.raises(PolicyDeniedError) as caught:
        store.ingest_stream([b"123", b"4"], max_bytes=3)
    assert caught.value.code == "object_too_large"
    assert _files(store.root) == CONTENTS
    assert store.ingest_stream([b"12", b"3"], max_bytes=3) == (_sha(b"123"), 3)


# --- pointers ---


@pytest.mark.parametrize("verdict", [None, True])
def test_pointer_moves_to_a_validated_asset(store: Store, verdict: bool | None) -> None:
    digest = store.put_asset(["next"])
    store.set_pointer("latest", digest, lambda payload: verdict)
    assert (store.get_pointer("latest"), store.get_pointer("candidate")) == (digest, None)


@pytest.mark.parametrize("failure", ["raises", "false", "missing", "corrupt", "replace"])
def test_failed_pointer_move_keeps_the_old_pointer(
    store: Store, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    digest = store.put_asset(["next"])
    path = store.root / "assets" / f"{digest}.json"
    validated: list[Any] = []
    if failure == "missing":
        path.unlink()
    elif failure == "corrupt":
        path.write_bytes(b'["evil"]')
    elif failure == "replace":

        def refuse(*_args: Any, **_kwargs: Any) -> None:
            raise OSError(errno.ENOSPC, "injected failure")

        monkeypatch.setattr(os, "replace", refuse)

    def validate(payload: Any) -> bool:
        validated.append(payload)
        if failure == "raises":
            raise LookupError("refused")
        return failure != "false"

    before = _files(store.root)
    with pytest.raises((LookupError, BettongError)) as caught:
        store.set_pointer("latest", digest, validate)
    codes = {
        "false": "pointer_refused",
        "missing": "object_missing",
        "corrupt": "object_corrupt",
        "replace": "write_failed",
    }
    assert getattr(caught.value, "code", None) == codes.get(failure)
    assert validated == ([["next"]] if failure in ("raises", "false", "replace") else [])
    assert _files(store.root) == before
    assert before["latest.json"] == CONTENTS["latest.json"]


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"", "invalid_json"),
        (b"[]", "pointer_corrupt"),
        (b"{}", "pointer_corrupt"),
        (b'{"digest":"../latest"}', "pointer_corrupt"),
        (b'{"digest":1}', "pointer_corrupt"),
        (CONTENTS["latest.json"][:-1] + b',"extra":1}', "pointer_corrupt"),
    ],
)
def test_damaged_pointer_is_not_served(store: Store, content: bytes, code: str) -> None:
    (store.root / "latest.json").write_bytes(content)
    with pytest.raises(ValidationError) as caught:
        store.get_pointer("latest")
    assert caught.value.code == code


# --- path safety ---


@pytest.mark.parametrize(
    "value",
    ["../latest", "../latest.json", "", KEY.upper(), KEY + "\n", KEY[:-1], "/" + KEY, None],
    ids=repr,
)
def test_digests_keys_and_pointer_names_cannot_traverse(store: Store, value: Any) -> None:
    digests: list[Callable[[], object]] = [
        lambda: store.raw_path(value),
        lambda: store.get_asset(value),
        lambda: store.get_asset_bytes(value),
        lambda: store.cache_get(value, _sha(PARSED)),
        lambda: store.cache_get(KEY, value),
        lambda: store.cache_put(value, b"new"),
        lambda: store.set_pointer("latest", value, _accept),
    ]
    names: list[Callable[[], object]] = [
        lambda: store.get_pointer(value),
        lambda: store.set_pointer(value, _sha(ASSET_BYTES), _accept),
    ]
    for calls, code in ((digests, "invalid_digest"), (names, "invalid_pointer")):
        for call in calls:
            with pytest.raises(ValidationError) as caught:
                call()
            assert caught.value.code == code
    assert _files(store.root) == CONTENTS


@pytest.mark.parametrize("operations", [READS, WRITES], ids=["read", "write"])
@pytest.mark.parametrize(
    ("plant", "name"),
    [(plant, name) for plant in ("file", "dangling", "fifo") for name in CONTENTS]
    + [("folder", name) for name in (*OBJECTS, CACHE_FILE)],
    ids=_name,
)
def test_planted_entry_is_refused(
    store: Store, outside: Path, operations: dict[str, Operation], plant: str, name: str
) -> None:
    """The link target holds the right bytes, so only the link itself can be the reason to refuse."""
    path = store.root / name
    target = outside / path.name
    if plant == "folder":
        path.parent.rename(outside / "moved")
        path.parent.symlink_to(outside / "moved")
    else:
        path.unlink()
        if plant == "file":
            target.write_bytes(CONTENTS[name])
        if plant == "fifo":
            os.mkfifo(path)
        else:
            path.symlink_to(target)
    before = _tree(outside)
    with pytest.raises(ValidationError) as caught:
        operations[name](store)
    assert caught.value.code == "store_path_unsafe"
    assert _tree(outside) == before


@pytest.mark.parametrize("name", ["raw", "assets", "cache", ".lock", "latest.json", "candidate.json"])
def test_writer_refuses_to_open_over_a_planted_link(root: Path, outside: Path, name: str) -> None:
    root.mkdir()
    (root / name).symlink_to(outside if "." not in name else outside / "absent")
    with pytest.raises(ValidationError) as caught:
        Store(root)
    assert caught.value.code == "store_path_unsafe"
    assert _tree(outside) == {}
    (root / name).unlink()
    Store(root).close()  # the refusal did not keep the lock


@pytest.mark.parametrize("readonly", [False, True])
@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda path, outside: path.symlink_to(outside), "data_root_unsafe"),
        (lambda path, outside: path.symlink_to(outside / "absent"), "data_root_unsafe"),
        (lambda path, outside: path.write_bytes(b""), "data_root_unsafe"),
    ],
    ids=["symlink", "dangling", "file"],
)
def test_root_must_be_a_real_directory(
    root: Path, outside: Path, make: Callable[[Path, Path], object], code: str, readonly: bool
) -> None:
    make(root, outside)
    with pytest.raises(PreconditionError) as caught:
        Store(root, readonly=readonly)
    assert caught.value.code == code
    assert _tree(outside) == {}


@pytest.mark.parametrize("readonly", [False, True])
def test_relative_root_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, readonly: bool) -> None:
    (tmp_path / "data").mkdir()
    monkeypatch.chdir(tmp_path)
    with pytest.raises(PreconditionError) as caught:
        Store(Path("data"), readonly=readonly)
    assert caught.value.code == "data_root_not_absolute"
    assert _tree(tmp_path) == {"data": None}


# --- lock, close, read-only, crashes, platform ---

TRY_TO_OPEN = """
from bettong.store import Store
try:
    Store(Path(sys.argv[1]))
    print("opened")
except Exception as error:
    print(error.code, error.retryable)
"""


def test_second_writer_is_refused_without_disturbing_the_first(root: Path) -> None:
    def chunks() -> Iterator[bytes]:
        yield b"first "
        with pytest.raises(BlockedError) as caught:
            Store(root)
        assert (caught.value.code, caught.value.retryable) == ("store_locked", True)
        assert _python(TRY_TO_OPEN, root).stdout == "store_locked True\n"
        yield b"second"

    with Store(root) as store:
        store.ingest_stream(chunks())
        assert _files(root) == {f"raw/{_sha(b'first second')}": b"first second"}
    assert _python(TRY_TO_OPEN, root).stdout == "opened\n"


def test_close_releases_the_lock_and_stops_writes_only(store: Store, tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(RAW)
    store.close()
    store.close()
    for write in (*WRITES.values(), lambda s: s.ingest_file(source)):
        with pytest.raises(PreconditionError) as caught:
            write(store)
        assert caught.value.code == "store_closed"
    assert READS[RAW_FILE](store) == RAW
    with pytest.raises(LookupError), Store(store.root):
        raise LookupError("inside the block")
    Store(store.root).close()


def test_readonly_reads_beside_a_writer_and_refuses_every_write(store: Store, tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.write_bytes(b"new bytes")
    before = _tree(store.root)
    with Store(store.root, readonly=True) as reader:
        assert [read(reader) for read in READS.values()] == [RAW, ASSET, ZIP, PARSED, _sha(ASSET_BYTES)]
        for write in (*WRITES.values(), lambda s: s.ingest_file(source)):
            with pytest.raises(PolicyDeniedError) as caught:
                write(reader)
            assert caught.value.code == "store_readonly"
    assert _tree(store.root) == before


def test_readonly_creates_nothing(root: Path) -> None:
    with pytest.raises(PreconditionError) as caught:
        Store(root, readonly=True)
    assert caught.value.code == "data_root_missing"
    assert not root.exists()
    root.mkdir()
    with Store(root, readonly=True) as reader:
        assert reader.get_pointer("latest") is None
        assert reader.cache_get(KEY, ABSENT) is None
        with pytest.raises(PreconditionError) as caught:
            reader.raw_path(ABSENT)
        assert caught.value.code == "object_missing"
    assert _tree(root) == {}


def test_killed_writer_leaves_nothing_that_is_served_counted_or_locked(root: Path) -> None:
    code = """
from bettong.store import Store
def chunks():
    yield b"x" * 100
    os._exit(9)
Store(Path(sys.argv[1])).ingest_stream(chunks())
"""
    assert _python(code, root).returncode == 9
    (leftover,) = _files(root)
    assert leftover.startswith("raw/")
    with Store(root, readonly=True) as reader, pytest.raises(ValidationError):
        reader.raw_path(Path(leftover).name)
    for folder in ("assets", f"cache/{KEY}"):
        (root / folder).mkdir(parents=True, exist_ok=True)
        (root / folder / LEFTOVER).write_bytes(b"x" * 100)
    (root / LEFTOVER).write_bytes(b"x" * 100)  # where a crashed pointer move leaves one
    with Store(root, max_total_bytes=10) as store:
        assert store.get_pointer("latest") is None
        store.ingest_stream([b"x" * 10])
    assert {name for name in _files(root) if "/" in name} == {f"raw/{_sha(b'x' * 10)}"}


def test_without_fcntl_only_readonly_opens(root: Path) -> None:
    result = _python(
        "sys.modules['fcntl'] = None\n" + TRY_TO_OPEN + "print(Path(sys.argv[1]).exists())\n"
        "Store(Path(sys.argv[2]), readonly=True)\nprint('read')",
        root,
        root.parent,
    )
    assert result.stdout == "platform_unsupported False\nFalse\nread\n"


# --- parser key ---


def test_parser_key_binds_content_order_extras_and_interpreter_but_not_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "moved").mkdir()
    paths = [tmp_path / name for name in ("reader.py", "policy.json", "moved/renamed.py")]
    for path, text in zip(paths, ("one", "two", "one"), strict=True):
        path.write_text(text)
    reader, policy, moved = paths

    base = Store.parser_key([reader, policy], {"lock": ABSENT})
    assert Store.parser_key([moved, policy], {"lock": ABSENT}) == base
    keys = [
        base,
        Store.parser_key([policy, reader], {"lock": ABSENT}),
        Store.parser_key([reader], {"lock": ABSENT}),
        Store.parser_key([reader, policy]),
        Store.parser_key([reader, policy], {"lock": KEY}),
        Store.parser_key([reader, policy], {"tool": ABSENT}),
    ]
    with monkeypatch.context() as patch:
        patch.setattr(sys, "version", "another interpreter")
        keys.append(Store.parser_key([reader, policy], {"lock": ABSENT}))
    reader.write_text("changed")
    keys.append(Store.parser_key([reader, policy], {"lock": ABSENT}))
    assert len(set(keys)) == len(keys)
    with pytest.raises(PreconditionError) as caught:
        Store.parser_key([tmp_path / "absent"])
    assert caught.value.code == "file_missing"


def test_the_lines_of_a_pack_are_encoded_a_thousand_at_a_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """One encode of a whole pack grew the resident size with every pack read."""
    sizes: list[int] = []
    real = store_module.canonical_json_bytes

    def counted(value: Any) -> bytes:
        sizes.append(len(value))
        return real(value)

    monkeypatch.setattr(store_module, "canonical_json_bytes", counted)
    assert store_module.pack_values(Path("pack"), b"1\n" * 2500) == [1] * 2500
    assert sizes == [1000, 1000, 500]


def test_the_check_by_thousands_accepts_what_one_encode_of_the_pack_accepts() -> None:
    lines = [b"1", b'"a"', b'{"a":1,"b":2}', b'{"b":2,"a":1}', b"[1, 2]", b"1.0", b'"\\u0061"', b"[[1],2]"]
    draw = random.Random(11)
    for _ in range(60):
        chosen = [draw.choice(lines[:3]) for _ in range(draw.choice([1, 999, 1000, 1001, 2500]))]
        for _ in range(draw.choice([0, 0, 1, 2])):
            chosen[draw.randrange(len(chosen))] = draw.choice(lines)
        data = b"".join(line + b"\n" for line in chosen)
        try:
            values = [loads_strict(line) for line in chosen]
            expected = None if canonical_json_bytes(values) == b"[" + b",".join(chosen) + b"]" else "refused"
        except BettongError as error:
            expected = error.code
        try:
            assert store_module.pack_values(Path("pack"), data) == [loads_strict(line) for line in chosen]
            found = None
        except BettongError as error:
            found = "refused" if error.code == "object_corrupt" else error.code
        assert found == expected, chosen
