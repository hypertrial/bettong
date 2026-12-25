"""Canonical JSON, sealed records, strict loading, atomic writes and the error envelope (spec suite 1)."""

import copy
import errno
import math
import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from bettong.canonical import (
    canonical_json_bytes,
    digest_of,
    file_sha256,
    load_json,
    loads_strict,
    seal_record,
    sha256_hex,
    verify_seal,
    write_atomic,
)
from bettong.errors import (
    BettongError,
    BlockedError,
    PolicyDeniedError,
    PreconditionError,
    ValidationError,
)

# Derived by hand: keys sorted at every level, no spaces, "é" written as raw UTF-8 (C3 A9), 0.5 unquoted.
KNOWN_PAYLOAD = {"b": [1, True, None], "a": "é", "c": {"z": 0.5, "y": "x"}}
KNOWN_BYTES = b'{"a":"\xc3\xa9","b":[1,true,null],"c":{"y":"x","z":0.5}}'
KNOWN_SHA256 = "5c4bbdcd04871754ff6c2f1d4665e13a72fc6d70b52a07c9d01d9aea597bb9fd"


def _circular() -> list[Any]:
    cycle: list[Any] = []
    cycle.append(cycle)
    return cycle


def _too_deep() -> list[Any]:
    nested: list[Any] = []
    for _ in range(100_000):
        nested = [nested]
    return nested


def _raise_eio(*_args: Any, **_kwargs: Any) -> None:
    raise OSError(errno.EIO, "injected failure")


def test_known_answer_digest() -> None:
    assert canonical_json_bytes(KNOWN_PAYLOAD) == KNOWN_BYTES
    assert sha256_hex(KNOWN_BYTES) == KNOWN_SHA256
    assert digest_of(KNOWN_PAYLOAD) == KNOWN_SHA256


def test_key_order_is_irrelevant_but_list_order_is_data() -> None:
    assert digest_of({"a": 1, "b": {"x": 1, "y": 2}}) == digest_of({"b": {"y": 2, "x": 1}, "a": 1})
    assert canonical_json_bytes((1, [2])) == b"[1,[2]]"
    assert digest_of([1, 2]) != digest_of([2, 1])


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_non_finite_numbers_are_rejected_at_depth(value: float) -> None:
    with pytest.raises(ValidationError) as info:
        canonical_json_bytes({"outer": [{"v": value}]})
    assert info.value.code == "not_canonical"


@pytest.mark.parametrize("value", [{1, 2}, b"bytes", object()])
def test_non_json_types_are_rejected(value: object) -> None:
    with pytest.raises(ValidationError) as info:
        canonical_json_bytes({"v": value})
    assert info.value.code == "not_canonical"


@pytest.mark.parametrize(
    "payload",
    [
        {"outer": [{1: "x"}]},
        {"outer": {None: 1}},
        {"outer": {True: 1}},
        {"outer": {1.5: 1}},
        {"outer": {"a": 1, 2: 3}},
    ],
)
def test_non_string_keys_are_rejected_at_depth(payload: dict[str, Any]) -> None:
    # json.dumps would silently coerce most of these keys, so they must be refused explicitly.
    with pytest.raises(ValidationError) as info:
        canonical_json_bytes(payload)
    assert info.value.code == "not_canonical"


@pytest.mark.parametrize("payload", [{"v": "\ud800"}, {"\udc00": 1}, {"k": ["ok", "\ud83d"]}])
def test_lone_surrogates_are_rejected(payload: dict[str, Any]) -> None:
    with pytest.raises(ValidationError) as info:
        canonical_json_bytes(payload)
    assert info.value.code == "not_canonical"


@pytest.mark.parametrize("build", [_circular, _too_deep])
def test_cycles_and_excessive_nesting_are_rejected(build: Callable[[], list[Any]]) -> None:
    with pytest.raises(ValidationError) as info:
        canonical_json_bytes(build())
    assert info.value.code == "not_canonical"


def test_canonicalisation_does_not_mutate_input() -> None:
    payload = {"b": [1, {"d": 2}], "a": (1,)}
    snapshot = copy.deepcopy(payload)
    canonical_json_bytes(payload)
    assert payload == snapshot
    assert type(payload["a"]) is tuple


def test_seal_round_trip() -> None:
    record = {"schema": "x", "n": 3, "items": ["é"]}
    sealed = seal_record(record)
    assert sealed == {**record, "digest": digest_of(record)}
    assert verify_seal(sealed) is True


def test_seal_replaces_stale_digest_without_mutating_input() -> None:
    record = {"n": 1, "digest": "stale"}
    snapshot = copy.deepcopy(record)
    sealed = seal_record(record)
    assert sealed["digest"] == digest_of({"n": 1})
    assert record == snapshot


@pytest.mark.parametrize(
    "tamper",
    [
        lambda r: {**r, "n": 2},  # changed value
        lambda r: {**r, "extra": True},  # added field
        lambda r: {k: v for k, v in r.items() if k != "n"},  # removed field
        lambda r: {k: v for k, v in r.items() if k != "digest"},  # digest missing
        lambda r: {**r, "digest": "0" * 64},  # digest wrong
    ],
)
def test_tampering_breaks_the_seal(tamper: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
    sealed = seal_record({"n": 1})
    assert verify_seal(sealed) is True
    assert verify_seal(tamper(sealed)) is False


@pytest.mark.parametrize("call", [seal_record, verify_seal])
def test_sealing_non_canonical_record_is_rejected(call: Callable[[dict[str, Any]], Any]) -> None:
    with pytest.raises(ValidationError) as info:
        call({"n": math.nan, "digest": "x"})
    assert info.value.code == "not_canonical"


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (b'{"a":[1,2.5,"\xc3\xa9"]}', {"a": [1, 2.5, "é"]}),
        ('{"a":null}', {"a": None}),
        ("1e308", 1e308),  # largest finite magnitude is still accepted
        ("0.10", 0.1),
        ("1e23", 1e23),  # a float prints back as 1e+23, which is the same number
        ("5e-324", 5e-324),  # smallest subnormal is not an underflow
    ],
)
def test_loads_strict_accepts_valid_json(data: bytes | str, expected: Any) -> None:
    assert loads_strict(data) == expected


def test_loads_strict_keeps_negative_zero() -> None:
    assert math.copysign(1, loads_strict("-0.0")) == -1


@pytest.mark.parametrize(
    "data",
    [
        b'{"a":1,"a":2}',  # duplicate top-level key
        b'{"o":{"k":1,"k":1}}',  # duplicate nested key with equal values
        "1e999",  # overflows to infinity
        "-1e999",
        "1e-400",  # underflows to zero
        "0.10000000000000000001",  # a float would round it
        "1e-99999999999999999999",
        "NaN",
        "Infinity",
        "-Infinity",
        b"\xff",  # invalid UTF-8
        b'"\xed\xa0\x80"',  # encoded surrogate is not UTF-8
        '{"a":1',  # truncated
        "",
        "1" * 5000,  # integer beyond Python's digit limit
        "[" * 100_000 + "]" * 100_000,  # nesting too deep to parse
    ],
)
def test_loads_strict_rejects_invalid_json(data: bytes | str) -> None:
    with pytest.raises(ValidationError) as info:
        loads_strict(data)
    assert info.value.code == "invalid_json"


def test_write_atomic_replaces_content_and_leaves_no_temp_file(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b"old")
    write_atomic(target, b"new")
    assert target.read_bytes() == b"new"
    assert _names(tmp_path) == ["state.json"]


@pytest.mark.parametrize("name", ["fsync", "replace"])
def test_write_atomic_failure_keeps_old_content_and_removes_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    target = tmp_path / "state.json"
    target.write_bytes(b"old")
    monkeypatch.setattr(os, name, _raise_eio)
    with pytest.raises(PreconditionError) as info:
        write_atomic(target, b"new")
    assert info.value.code == "write_failed"
    assert target.read_bytes() == b"old"
    assert _names(tmp_path) == ["state.json"]


def test_write_atomic_failure_on_new_file_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(os, "replace", _raise_eio)
    with pytest.raises(PreconditionError) as info:
        write_atomic(tmp_path / "state.json", b"new")
    assert info.value.code == "write_failed"
    assert _names(tmp_path) == []


def test_write_atomic_directory_fsync_failure_still_leaves_new_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_fsync = os.fsync

    def fsync_directory_fails(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            _raise_eio()
        real_fsync(fd)

    target = tmp_path / "state.json"
    target.write_bytes(b"old")
    monkeypatch.setattr(os, "fsync", fsync_directory_fails)
    with pytest.raises(PreconditionError) as info:
        write_atomic(target, b"new")
    assert info.value.code == "write_failed"
    assert target.read_bytes() == b"new"


def test_write_atomic_missing_parent_directory_is_write_failed(tmp_path: Path) -> None:
    with pytest.raises(PreconditionError) as info:
        write_atomic(tmp_path / "missing" / "state.json", b"new")
    assert info.value.code == "write_failed"


def test_file_sha256_matches_in_memory_digest(tmp_path: Path) -> None:
    data = bytes(range(256)) * 4096  # 1 MiB, several read chunks
    path = tmp_path / "blob.bin"
    path.write_bytes(data)
    assert file_sha256(path) == sha256_hex(data)


def test_missing_files_and_invalid_json_files(tmp_path: Path) -> None:
    with pytest.raises(PreconditionError) as missing:
        file_sha256(tmp_path / "absent")
    assert missing.value.code == "file_missing"
    with pytest.raises(PreconditionError) as missing_json:
        load_json(tmp_path / "absent.json")
    assert missing_json.value.code == "file_missing"
    (tmp_path / "bad.json").write_bytes(b'{"a":NaN}')
    with pytest.raises(ValidationError) as bad:
        load_json(tmp_path / "bad.json")
    assert bad.value.code == "invalid_json"


@pytest.mark.parametrize(
    ("cls", "code", "exit_code"),
    [
        (BettongError, "internal", 1),
        (ValidationError, "validation_failed", 2),
        (BlockedError, "blocked", 3),
        (PolicyDeniedError, "policy_denied", 4),
        (PreconditionError, "precondition_failed", 5),
    ],
)
def test_error_classes_have_default_code_and_exit_code(
    cls: type[BettongError], code: str, exit_code: int
) -> None:
    assert issubclass(cls, BettongError)
    assert cls("message").code == code
    assert cls.exit_code == exit_code


def test_error_to_dict_is_the_envelope_entry() -> None:
    error = PreconditionError("gone", code="file_missing", next_action="Create it.", retryable=True)
    assert error.to_dict() == {
        "code": "file_missing",
        "message": "gone",
        "next_action": "Create it.",
        "retryable": True,
    }
    assert BettongError("m").to_dict() == {
        "code": "internal",
        "message": "m",
        "next_action": "",
        "retryable": False,
    }


def _names(directory: Path) -> list[str]:
    return sorted(entry.name for entry in directory.iterdir())
